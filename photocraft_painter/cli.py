"""Interactive CLI and REPL for PhotoCraft Painter."""

from __future__ import annotations

import argparse
import asyncio
import io
import logging
import os
from pathlib import Path
import sys
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.prompt import Confirm, Prompt

from photocraft_painter import __version__
from photocraft_painter.artist import execute_live_drawing
from photocraft_painter.composer import (
    parse_prompt_and_images,
    plan_artwork,
    plan_refinement_artwork,
    validate_image_files,
)
from photocraft_painter.config import PainterConfig
from photocraft_painter.desktop import is_desktop_running, launch_desktop
from photocraft_painter.mcp_client import PhotocraftMcpClient, connect_mcp_bridge
from photocraft_painter.models import (
    build_models_table,
    get_all_model_choices,
    resolve_model_selection,
)
from photocraft_painter.styles import STYLE_PRESETS, get_style

console = Console()
logger = logging.getLogger(__name__)


def print_banner(config: PainterConfig) -> None:
    """Print welcoming banner and configuration summary."""
    if config.provider == "ollama":
        engine_name = f"Ollama ({config.ollama_model})"
        engine_target = config.ollama_host
    elif config.provider in ("gemini", "google"):
        engine_name = f"Gemini ({config.gemini_model})"
        engine_target = config.gemini_base_url or "https://generativelanguage.googleapis.com/v1beta/openai/"
    else:
        engine_name = f"OpenAI ({config.openai_model})"
        engine_target = config.openai_base_url or "api.openai.com"

    style_preset = get_style(config.style)
    loop_val = getattr(config, "loop", 1)
    loop_desc = "single pass (no resubmission)" if loop_val == 1 else f"{loop_val - 1} critique & refinement {'pass' if loop_val - 1 == 1 else 'passes'}"
    steps_val = getattr(config, "steps", 1)
    steps_desc = "single static frame" if steps_val == 1 else f"{steps_val} frames (cel animation mode)"

    text = (
        f"[bold cyan]PhotoCraft Painter[/] [dim]v{__version__}[/]\n"
        f"[dim]Artistic Style:[/] [bold cyan]{style_preset.name.upper()}[/] [dim]({style_preset.description})[/]\n"
        f"[dim]Detail Level:[/]   [bold yellow]{config.detail_level}/25[/] [dim](~{config.detail_level * 10} brushstrokes across all layers)[/]\n"
        f"[dim]Animation Steps:[/] [bold yellow]{steps_val}/24[/] [dim]({steps_desc})[/]\n"
        f"[dim]Refinement Loop:[/] [bold yellow]{loop_val}/5[/] [dim]({loop_desc})[/]\n"
        f"[dim]AI Composer:[/]    [yellow]{engine_name}[/] [dim]at[/] [cyan]{engine_target}[/]\n"
        f"[dim]Bridge Target:[/]  [green]127.0.0.1:{config.control_port}[/]\n"
        f"[dim]Drawing Speed:[/]  [magenta]{config.step_delay}s per step[/]"
    )
    console.print(Panel(text, title="🎨 PhotoCraft Live MCP Painter", border_style="cyan"))


async def draw_prompt(
    client: PhotocraftMcpClient,
    prompt_text: str,
    config: PainterConfig,
) -> None:
    """Compose and animate drawing of a prompt (with optional vision reference images)."""
    clean_text, images = parse_prompt_and_images(prompt_text)
    try:
        validate_image_files(images)
    except Exception as e:
        console.print(f"[bold red]✗ Image error:[/] {e}\n")
        return

    effective_prompt = clean_text or (
        f"Recreate an expressive artist illustration inspired by the reference image{'s' if len(images) > 1 else ''}"
        if images
        else prompt_text
    )

    task_desc = f"'{effective_prompt}'"
    if images:
        img_names = ", ".join(f"'{p.name}'" for p in images)
        task_desc += f" [dim](reference: {img_names})[/]"

    task_type = f"animation plan ({config.steps} frames)" if config.steps > 1 else "illustration plan"
    with Progress(
        SpinnerColumn(),
        TextColumn(f"[bold cyan]Composing {task_type} for:[/] {{task.description}}"),
        console=console,
        transient=True,
    ) as progress:
        progress.add_task(description=task_desc, total=None)
        if config.steps > 1:
            from photocraft_painter.animator import plan_animation
            plan, source = plan_animation(effective_prompt, config, config.default_width, config.default_height, images=images)
        else:
            plan, source = plan_artwork(effective_prompt, config, config.default_width, config.default_height, images=images)

    title = plan.get("title", effective_prompt)
    steps = plan.get("steps", [])
    if config.steps > 1:
        strokes_per_frame = plan.get("strokes_per_frame", 0)
        console.print(f"[bold green]✓[/] Composed [bold]{title}[/] ({config.steps} frames @ {strokes_per_frame} strokes/frame via [cyan]{source}[/])")
    else:
        console.print(f"[bold green]✓[/] Composed [bold]{title}[/] ({len(steps)} steps via [cyan]{source}[/])")
    if images:
        console.print(f"  [dim]Visual reference from:[/] {', '.join(f'[cyan]{p}[/]' for p in images)}")
    console.print(f"[dim]Watching canvas update live in PhotoCraft...[/]")

    def on_progress(idx: int, total: int, name: str, step: dict[str, Any]) -> None:
        cmd = step.get("cmd") or step.get("id") or ""
        params = step.get("params", {})
        if cmd == "paint.bucket":
            col = params.get("color", "")
            x = params.get("x", 0)
            y = params.get("y", 0)
            desc = f"paint bucket {col} @ ({x}, {y})"
        elif cmd == "paint.stroke":
            kind = params.get("kind", "")
            fill = params.get("fill") or ("eraser" if params.get("erase") else "brush stroke")
            desc = f"{kind} {fill}".strip()
        else:
            kind = params.get("kind", "")
            fill = params.get("fill") or "outline"
            desc = f"{kind} {fill}".strip()
        console.print(
            f"  [cyan]({idx:02d}/{total:02d})[/] [bold]{name}[/] "
            f"[dim]({desc})[/]"
        )

    def on_error(idx: int, total: int, name: str, err_msg: str) -> None:
        console.print(
            f"  [yellow]({idx:02d}/{total:02d}) ⚠ Skipped minor step '{name}':[/] [dim]{err_msg}[/]"
        )

    summary = await execute_live_drawing(
        client,
        plan,
        config,
        on_step_progress=on_progress,
        on_step_error=on_error,
        create_canvas=True,
    )
    if config.steps > 1:
        console.print(
            f"[bold green]✓ Animation rendering complete![/] "
            f"[dim]({summary.get('frames_drawn', config.steps)} frames generated, all layers visible on screen)[/]\n"
            f"[dim]Tip: Use [cyan]/play[/] to preview animation in PhotoCraft, or [cyan]/steps 1[/] to return to static drawing.[/]\n"
        )
    else:
        console.print(
            f"[bold green]✓ Initial pass complete![/] "
            f"[dim]({summary['steps_drawn']}/{summary['total_steps']} steps rendered)[/]\n"
        )

    loop_total = getattr(config, "loop", 1)
    refinement_passes = max(0, loop_total - 1) if config.steps == 1 else 0

    phase_names = {
        1: "Phase 1: Complete Occlusion Repair & Solid Base Flats",
        2: "Phase 2: Volumetric Form Modeling & Waterline Grounding",
        3: "Phase 3: Facial Features, Anatomy & Dynamic Splashes",
        4: "Phase 4: Master Vector Inking & Specular Highlights",
    }

    for loop_i in range(1, refinement_passes + 1):
        phase_title = phase_names.get(min(loop_i, 4), "Progressive Art Refinement")
        console.print(
            f"[bold cyan]─── Refinement Loop Pass {loop_i}/{refinement_passes}: {phase_title} (loop setting: {loop_total}) ───[/]"
        )
        canvas_png: Path | None = None
        try:
            with Progress(
                SpinnerColumn(),
                TextColumn("[bold cyan]Exporting canvas snapshot for critique...[/]"),
                console=console,
                transient=True,
            ) as progress:
                progress.add_task(description="capture", total=None)
                canvas_png = await client.capture_png()

            with Progress(
                SpinnerColumn(),
                TextColumn(f"[bold cyan]AI analyzing in-progress image & planning {phase_title} (pass {loop_i}/{refinement_passes})...[/]"),
                console=console,
                transient=True,
            ) as progress:
                progress.add_task(description="refine", total=None)
                refine_plan, refine_source = plan_refinement_artwork(
                    effective_prompt,
                    config,
                    current_image=canvas_png,
                    loop_iteration=loop_i,
                    total_iterations=refinement_passes,
                    width=config.default_width,
                    height=config.default_height,
                    images=images,
                )

            critique = refine_plan.get("critique")
            if critique:
                console.print(
                    Panel(
                        f"[yellow]{critique}[/]",
                        title=f"🔍 AI Critique & Problem Analysis (Pass {loop_i})",
                        border_style="yellow",
                    )
                )

            refine_steps = refine_plan.get("steps", [])
            console.print(
                f"[bold green]✓[/] Refinement plan ready ({len(refine_steps)} corrective strokes via [cyan]{refine_source}[/])"
            )
            console.print(f"[dim]Applying refinement brushstrokes directly to active canvas...[/]")

            refine_summary = await execute_live_drawing(
                client,
                refine_plan,
                config,
                on_step_progress=on_progress,
                on_step_error=on_error,
                create_canvas=False,
            )
            console.print(
                f"[bold green]✓ Refinement pass {loop_i} complete![/] "
                f"[dim]({refine_summary['steps_drawn']}/{refine_summary['total_steps']} corrective steps rendered)[/]\n"
            )
        except Exception as e:
            console.print(f"[bold yellow]⚠ Refinement pass {loop_i} encountered an error:[/] {e}\n")
        finally:
            if canvas_png and canvas_png.exists():
                try:
                    canvas_png.unlink()
                except Exception:
                    pass

    if config.style.lower() == "pencil" and config.steps == 1:
        try:
            from photocraft_painter.artist import merge_drawing_layers_to_single_layer
            await merge_drawing_layers_to_single_layer(client, target_name="Pencil Drawing")
        except Exception as e:
            logger.debug("Final pencil layer consolidation check: %s", e)

    console.print(
        f"[bold green]✨ Artwork complete on your PhotoCraft screen![/]\n"
    )


async def improve_existing_drawing(
    client: PhotocraftMcpClient,
    prompt_text: str,
    config: PainterConfig,
) -> dict[str, Any] | None:
    """Improve or add details to the currently open drawing in PhotoCraft.

    Captures the active canvas as a PNG snapshot, inspects its real dimensions,
    plans additive strokes/fills on top of the existing artwork or skeleton,
    and executes them directly on the active document without creating a new canvas.
    """
    clean_text, images = parse_prompt_and_images(prompt_text or "")
    try:
        validate_image_files(images)
    except Exception as e:
        console.print(f"[bold red]✗ Image error:[/] {e}\n")
        return None

    # 1. Inspect the active document in PhotoCraft
    doc_info: dict[str, Any] = {}
    try:
        if hasattr(client, "doc_inspect") and callable(client.doc_inspect):
            raw_info = await client.doc_inspect()
        else:
            raw_info = await client.command_run("document.inspect", {})
        if isinstance(raw_info, dict):
            doc_info = raw_info
    except Exception as e:
        console.print(f"[bold red]✗ Could not inspect active document:[/] {e}\n")
        return None

    nested_doc = doc_info.get("document") if isinstance(doc_info.get("document"), dict) else {}
    layers = doc_info.get("layers") if isinstance(doc_info.get("layers"), list) else nested_doc.get("layers")
    if not doc_info or (layers is not None and len(layers) == 0):
        console.print(
            "[yellow]No active drawing found in PhotoCraft.[/] Open or create a document first, then run [cyan]/improve[/].\n"
        )
        return None

    doc_width = int(doc_info.get("width") or nested_doc.get("width") or config.default_width)
    doc_height = int(doc_info.get("height") or nested_doc.get("height") or config.default_height)
    doc_title = str(doc_info.get("title") or doc_info.get("name") or nested_doc.get("title") or nested_doc.get("name") or "Active Drawing")

    effective_prompt = clean_text or (
        "Add details, shading, form modeling, and finishing polish to complete and improve this existing drawing"
    )

    console.print(
        f"[bold cyan]✨ Improving active document:[/] [bold]{doc_title}[/] "
        f"[dim]({doc_width}x{doc_height}) — '{effective_prompt}'[/]"
    )

    def on_progress(idx: int, total: int, name: str, step: dict[str, Any]) -> None:
        cmd = step.get("cmd") or step.get("id") or ""
        params = step.get("params", {})
        if cmd == "paint.bucket":
            col = params.get("color", "")
            x = params.get("x", 0)
            y = params.get("y", 0)
            desc = f"paint bucket {col} @ ({x}, {y})"
        elif cmd == "paint.stroke":
            kind = params.get("kind", "")
            fill = params.get("fill") or ("eraser" if params.get("erase") else "brush stroke")
            desc = f"{kind} {fill}".strip()
        else:
            kind = params.get("kind", "")
            fill = params.get("fill") or "outline"
            desc = f"{kind} {fill}".strip()
        console.print(
            f"  [cyan]({idx:02d}/{total:02d})[/] [bold]{name}[/] "
            f"[dim]({desc})[/]"
        )

    def on_error(idx: int, total: int, name: str, err_msg: str) -> None:
        console.print(
            f"  [yellow]({idx:02d}/{total:02d}) ⚠ Skipped minor step '{name}':[/] [dim]{err_msg}[/]"
        )

    total_passes = max(1, int(getattr(config, "loop", 1)))
    last_summary: dict[str, Any] | None = None

    for pass_i in range(1, total_passes + 1):
        if total_passes > 1:
            console.print(
                f"[bold cyan]─── Improvement Pass {pass_i}/{total_passes} ───[/]"
            )
        canvas_png: Path | None = None
        try:
            with Progress(
                SpinnerColumn(),
                TextColumn("[bold cyan]Capturing current canvas snapshot...[/]"),
                console=console,
                transient=True,
            ) as progress:
                progress.add_task(description="capture", total=None)
                canvas_png = await client.capture_png()

            with Progress(
                SpinnerColumn(),
                TextColumn(f"[bold cyan]AI analyzing existing drawing & planning additions (pass {pass_i}/{total_passes})...[/]"),
                console=console,
                transient=True,
            ) as progress:
                progress.add_task(description="improve", total=None)
                improve_plan, improve_source = plan_refinement_artwork(
                    effective_prompt,
                    config,
                    current_image=canvas_png,
                    loop_iteration=pass_i,
                    total_iterations=total_passes,
                    width=doc_width,
                    height=doc_height,
                    images=images,
                    improve_existing=True,
                )

            critique = improve_plan.get("critique")
            if critique:
                console.print(
                    Panel(
                        f"[yellow]{critique}[/]",
                        title=f"🔍 AI Analysis & Improvement Plan (Pass {pass_i})",
                        border_style="yellow",
                    )
                )

            improve_steps = improve_plan.get("steps", [])
            console.print(
                f"[bold green]✓[/] Improvement plan ready ({len(improve_steps)} steps via [cyan]{improve_source}[/])"
            )
            console.print("[dim]Adding improvements on new layer(s) in PhotoCraft...[/]")

            last_summary = await execute_live_drawing(
                client,
                improve_plan,
                config,
                on_step_progress=on_progress,
                on_step_error=on_error,
                create_canvas=False,
                merge_layers=False,
            )
            console.print(
                f"[bold green]✓ Improvement pass {pass_i} complete![/] "
                f"[dim]({last_summary['steps_drawn']}/{last_summary['total_steps']} steps rendered)[/]\n"
            )
        except Exception as e:
            console.print(f"[bold yellow]⚠ Improvement pass {pass_i} encountered an error:[/] {e}\n")
        finally:
            if canvas_png and canvas_png.exists():
                try:
                    canvas_png.unlink()
                except Exception:
                    pass

    console.print("[bold green]✨ Existing drawing updated in PhotoCraft![/]\n")
    return last_summary


async def run_repl(client: PhotocraftMcpClient, config: PainterConfig) -> None:
    """Run interactive REPL loop."""
    print_banner(config)
    console.print(
        "[bold]Type any prompt to draw live on screen.[/] Commands: [cyan]/improve [goal][/], [cyan]/style <name>[/], [cyan]/model <name|#>[/], [cyan]/detail <1-25>[/], [cyan]/steps <1-24>[/], [cyan]/play [doc|fps][/], [cyan]/movie [fps][/], [cyan]/docs[/], [cyan]/loop <1-5>[/], [cyan]/export <file>[/], [cyan]/speed <sec>[/], [cyan]/quit[/]\n"
        "[dim]Tip: Use /improve <goal> to add details to the active drawing, or file:<path> to reference images[/]\n"
    )

    while True:
        try:
            user_input = Prompt.ask("[bold magenta]🎨 Prompt[/]").strip()
        except (KeyboardInterrupt, EOFError):
            console.print("\n[dim]Exiting PhotoCraft Painter.[/]")
            break

        if not user_input:
            continue

        if user_input.lower() in ("/quit", "/exit", "exit", "quit"):
            console.print("[dim]Goodbye![/]")
            break

        if user_input.startswith("/style"):
            parts = user_input.split(maxsplit=1)
            if len(parts) > 1:
                requested_style = parts[1].strip().lower()
                if requested_style in STYLE_PRESETS:
                    config.style = requested_style
                    preset = STYLE_PRESETS[requested_style]
                    console.print(
                        f"[bold green]✓[/] Artistic style set to [bold cyan]{preset.name.upper()}[/]\n"
                        f"  [dim]{preset.description}[/]\n"
                    )
                else:
                    available = ", ".join(f"[bold cyan]{k}[/]" for k in STYLE_PRESETS.keys())
                    console.print(
                        f"[red]Unknown style '{parts[1]}'.[/] Available styles: {available}\n"
                    )
            else:
                current_preset = get_style(config.style)
                console.print(
                    f"[bold]Active Artistic Style:[/] [bold cyan]{current_preset.name.upper()}[/] [dim]({current_preset.description})[/]\n"
                    f"[bold]Available Styles:[/]"
                )
                for k, p in STYLE_PRESETS.items():
                    active_marker = "[bold green]▶ (active)[/]" if k == current_preset.id else "  "
                    console.print(f"  {active_marker} [bold cyan]{p.id:10s}[/] : {p.description}")
                console.print("\n[dim]To switch styles, use: /style <name> (e.g. /style dreamlike)[/]\n")
            continue

        if user_input.startswith(("/model", "/models")):
            parts = user_input.split(maxsplit=1)
            choices = get_all_model_choices(config.ollama_host)
            current_active = config.active_model

            if len(parts) > 1:
                arg = parts[1].strip()
                try:
                    new_model, new_provider = resolve_model_selection(arg, choices)
                    config.provider = new_provider
                    if new_provider == "ollama":
                        config.ollama_model = new_model
                    elif new_provider in ("gemini", "google"):
                        config.gemini_model = new_model
                    else:
                        config.openai_model = new_model

                    console.print(
                        f"[bold green]✓[/] Active model switched to: [bold cyan]{new_model}[/] "
                        f"[dim](Provider: {new_provider.upper()})[/]\n"
                    )
                    if new_provider in ("gemini", "google") and not config.gemini_api_key:
                        console.print(
                            "[yellow]⚠ Note: GEMINI_API_KEY (or GOOGLE_API_KEY) environment variable is not set. "
                            "Google Gemini requests may fail unless configured.[/]\n"
                        )
                    elif new_provider == "openai" and not config.openai_api_key:
                        console.print(
                            "[yellow]⚠ Note: OPENAI_API_KEY environment variable is not set. "
                            "Cloud API requests may fail unless configured.[/]\n"
                        )
                except ValueError as err:
                    console.print(f"[red]{err}[/]\n")
            else:
                table = build_models_table(choices, current_active, config.provider)
                console.print(table)
                console.print(
                    f"\n[bold]Current Active Model:[/] [bold cyan]{current_active}[/] "
                    f"[dim](Provider: {config.provider.upper()})[/]"
                )
                try:
                    selection = Prompt.ask(
                        "\n[bold magenta]Select model[/] [dim](enter # or name, or press Enter to keep current)[/]",
                        default="",
                    ).strip()
                except (KeyboardInterrupt, EOFError):
                    console.print("\n")
                    continue

                if selection:
                    try:
                        new_model, new_provider = resolve_model_selection(selection, choices)
                        config.provider = new_provider
                        if new_provider == "ollama":
                            config.ollama_model = new_model
                        elif new_provider in ("gemini", "google"):
                            config.gemini_model = new_model
                        else:
                            config.openai_model = new_model

                        console.print(
                            f"[bold green]✓[/] Active model switched to: [bold cyan]{new_model}[/] "
                            f"[dim](Provider: {new_provider.upper()})[/]\n"
                        )
                        if new_provider in ("gemini", "google") and not config.gemini_api_key:
                            console.print(
                                "[yellow]⚠ Note: GEMINI_API_KEY (or GOOGLE_API_KEY) environment variable is not set. "
                                "Google Gemini requests may fail unless configured.[/]\n"
                            )
                        elif new_provider == "openai" and not config.openai_api_key:
                            console.print(
                                "[yellow]⚠ Note: OPENAI_API_KEY environment variable is not set. "
                                "Cloud API requests may fail unless configured.[/]\n"
                            )
                    except ValueError as err:
                        console.print(f"[red]{err}[/]\n")
                else:
                    console.print(f"[dim]Keeping current model: {current_active}[/]\n")
            continue

        if user_input.startswith("/detail"):
            parts = user_input.split(maxsplit=1)
            if len(parts) > 1:
                try:
                    lvl = int(parts[1])
                    if 1 <= lvl <= 25:
                        config.detail_level = lvl
                        console.print(f"[bold green]✓[/] Detail level set to {config.detail_level}/25 (~{config.detail_level * 10} brushstrokes)\n")
                    else:
                        console.print("[red]Detail level must be between 1 and 25[/]\n")
                except ValueError:
                    console.print("[red]Invalid detail level (expected integer 1-25)[/]\n")
            else:
                console.print(f"[cyan]Current detail level:[/] {config.detail_level}/25 (~{config.detail_level * 10} brushstrokes)\n")
            continue

        if user_input.startswith("/loop"):
            parts = user_input.split(maxsplit=1)
            if len(parts) > 1:
                try:
                    lvl = int(parts[1])
                    if 1 <= lvl <= 5:
                        config.loop = lvl
                        passes = lvl - 1
                        pass_desc = "single pass (no resubmission)" if passes == 0 else f"{passes} critique & refinement {'pass' if passes == 1 else 'passes'}"
                        console.print(f"[bold green]✓[/] Refinement loop set to [bold cyan]{config.loop}[/] [dim]({pass_desc})[/]\n")
                    else:
                        console.print("[red]Loop setting must be an integer between 1 and 5[/]\n")
                except ValueError:
                    console.print("[red]Invalid loop setting (expected integer 1-5)[/]\n")
            else:
                passes = config.loop - 1
                pass_desc = "single pass (no resubmission)" if passes == 0 else f"{passes} critique & refinement {'pass' if passes == 1 else 'passes'}"
                console.print(f"[cyan]Current loop setting:[/] [bold]{config.loop}[/]/5 [dim]({pass_desc})[/]\n"
                              f"[dim]Use /loop <1-5> to set (1 = standard single pass; 2-5 = submits rendered PNG back to AI for iterative refinement)[/]\n")
            continue

        if user_input.startswith("/steps"):
            parts = user_input.split(maxsplit=1)
            if len(parts) > 1:
                try:
                    lvl = int(parts[1])
                    if 1 <= lvl <= 24:
                        config.steps = lvl
                        desc = "single static frame" if config.steps == 1 else f"{config.steps} frames (cel animation mode)"
                        console.print(f"[bold green]✓[/] Animation steps set to [bold cyan]{config.steps}[/] [dim]({desc})[/]\n")
                    else:
                        console.print("[red]Steps setting must be an integer between 1 and 24[/]\n")
                except ValueError:
                    console.print("[red]Invalid steps setting (expected integer 1-24)[/]\n")
            else:
                desc = "single static frame" if config.steps == 1 else f"{config.steps} frames (cel animation mode)"
                console.print(f"[cyan]Current animation steps setting:[/] [bold]{config.steps}[/]/24 [dim]({desc})[/]\n"
                              f"[dim]Use /steps <1-24> to set (1 = standard static drawing; 2-24 = generates multi-layer animation with one layer per frame)[/]\n")
            continue

        if user_input.startswith("/play"):
            parts = user_input.split()
            target_doc: str | int | None = None
            fps: float = 12.0

            if len(parts) == 2:
                val = parts[1]
                try:
                    num = float(val)
                    if num > 0 and num <= 60:
                        fps = num
                    else:
                        target_doc = val
                except ValueError:
                    target_doc = val
            elif len(parts) >= 3:
                target_doc = parts[1]
                try:
                    fps = float(parts[2])
                except ValueError:
                    pass

            from photocraft_painter.artist import play_live_animation
            target_desc = f"'{target_doc}'" if target_doc is not None else "active document tab"
            console.print(f"[bold cyan]▶ Playing animation in PhotoCraft ({target_desc} @ {fps:.1f} fps)...[/]")
            console.print("[dim]Press Enter to stop playback (or Ctrl+C)...[/]\n")

            stop_evt = asyncio.Event()
            loop = asyncio.get_running_loop()
            reader_added = False

            def on_stdin_readable() -> None:
                try:
                    sys.stdin.readline()
                except Exception:
                    pass
                stop_evt.set()

            try:
                if hasattr(sys.stdin, "fileno"):
                    loop.add_reader(sys.stdin.fileno(), on_stdin_readable)
                    reader_added = True
            except (NotImplementedError, io.UnsupportedOperation, AttributeError, OSError, ValueError):
                pass

            def on_frame_tick(cur: int, tot: int, name: str) -> None:
                sys.stdout.write(f"\r  Frame {cur:02d}/{tot:02d} : {name}    ")
                sys.stdout.flush()

            try:
                play_res = await play_live_animation(
                    client,
                    target_doc=target_doc,
                    fps=fps,
                    stop_event=stop_evt,
                    on_frame_change=on_frame_tick,
                )
                if play_res.get("status") == "error":
                    console.print(f"\n[bold red]✗ Playback notice:[/] {play_res.get('message')}\n")
                else:
                    console.print(f"\n[bold green]■ Playback complete.[/] [dim]({play_res.get('loops_completed', 0)} loops completed. All frames kept visible.)[/]\n")
            except (KeyboardInterrupt, asyncio.CancelledError):
                stop_evt.set()
                console.print("\n[dim]Playback stopped. All frame layers restored to visible.[/]\n")
            finally:
                stop_evt.set()
                if reader_added:
                    try:
                        loop.remove_reader(sys.stdin.fileno())
                    except Exception:
                        pass
                try:
                    import termios
                    if hasattr(sys.stdin, "isatty") and sys.stdin.isatty():
                        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
                except Exception:
                    pass
            continue

        if user_input.startswith("/movie"):
            parts = user_input.split()
            target_doc: str | int | None = None
            fps: float = 5.0

            if len(parts) == 2:
                val = parts[1]
                try:
                    num = float(val)
                    if 0.1 <= num <= 120.0:
                        fps = num
                    else:
                        target_doc = val
                except ValueError:
                    target_doc = val
            elif len(parts) >= 3:
                target_doc = parts[1]
                try:
                    num = float(parts[2])
                    if 0.1 <= num <= 120.0:
                        fps = num
                except ValueError:
                    pass

            from photocraft_painter.movie import check_movie_dependencies, export_document_movie

            available, missing = check_movie_dependencies()
            if not available:
                console.print(
                    f"\n[bold red]✗ Missing dependency:[/] {' and '.join(missing)} must be installed to export movies.\n"
                    f"  [dim]Please install {' and '.join(missing)} using your package manager (e.g. 'sudo apt install ffmpeg imagemagick').[/]\n"
                )
                continue

            target_desc = f"'{target_doc}'" if target_doc is not None else "active document tab"
            console.print(f"[bold cyan]🎬 Exporting animation movie from {target_desc} @ {fps:.1f} fps...[/]")

            def on_frame_step(cur: int, tot: int, name: str) -> None:
                sys.stdout.write(f"\r  Capturing frame {cur:02d}/{tot:02d} : {name}    ")
                sys.stdout.flush()

            def on_status_msg(msg: str) -> None:
                console.print(f"\n[dim]{msg}[/]")

            try:
                result = await export_document_movie(
                    client=client,
                    target_doc=target_doc,
                    fps=fps,
                    on_frame_progress=on_frame_step,
                    on_status=on_status_msg,
                )
                sys.stdout.write("\r" + " " * 60 + "\r")
                sys.stdout.flush()

                if result.get("status") == "error":
                    console.print(f"[bold red]✗ Movie export failed:[/] {result.get('message')}\n")
                else:
                    out_path = result.get("path")
                    frames_tot = result.get("frames_count", 0)
                    dur = result.get("duration", 0.0)
                    size = result.get("size_bytes", 0)
                    size_kb = size / 1024.0
                    size_str = f"{size_kb / 1024.0:.2f} MB" if size_kb > 1024.0 else f"{size_kb:.1f} KB"
                    console.print(
                        f"[bold green]✓ Movie exported successfully![/]\n"
                        f"  [cyan]File:[/] [bold]{out_path}[/]\n"
                        f"  [dim]Stats: {frames_tot} frames @ {fps:.1f} fps ({dur:.1f}s, {size_str})[/]\n"
                    )
            except Exception as e:
                console.print(f"\n[bold red]✗ Error exporting movie:[/] {e}\n")
            continue

        if user_input in ("/docs", "/documents"):
            from photocraft_painter.artist import list_open_documents
            docs = await list_open_documents(client)
            if not docs:
                console.print("[yellow]No open documents found in PhotoCraft.[/]\n")
            else:
                console.print("[bold]Open Document Tabs in PhotoCraft:[/]")
                for d in docs:
                    console.print(f"  [cyan][{d['index']}][/] [bold]{d['title']}[/] [dim]({d.get('width', '?')}x{d.get('height', '?')}, {d.get('layers_count', '?')} layers)[/]")
                console.print("[dim]Tip: Use /play <index|name> to designate any open document to play (e.g. /play 0 12)[/]\n")
            continue

        if user_input.startswith("/export"):
            parts = user_input.split(maxsplit=1)
            target = parts[1].strip() if len(parts) > 1 else "output.png"
            try:
                await client.doc_export(target)
                console.print(f"[bold green]✓[/] Exported active document to [cyan]{target}[/]\n")
            except Exception as e:
                console.print(f"[bold red]✗ Export failed:[/] {e}\n")
            continue

        if user_input.startswith("/speed"):
            parts = user_input.split(maxsplit=1)
            if len(parts) > 1:
                try:
                    config.step_delay = max(0.0, float(parts[1]))
                    console.print(f"[bold green]✓[/] Live animation delay set to {config.step_delay}s\n")
                except ValueError:
                    console.print("[red]Invalid speed number (expected float in seconds)[/]\n")
            continue

        if user_input.startswith(("/improve", "/refine")):
            parts = user_input.split(maxsplit=1)
            goal = parts[1].strip() if len(parts) > 1 else ""
            try:
                await improve_existing_drawing(client, goal, config)
            except (KeyboardInterrupt, asyncio.CancelledError):
                console.print("\n[dim]Improvement interrupted by user.[/]\n")
            except Exception as e:
                console.print(f"[bold red]✗ Error during improvement:[/] {e}\n")
            continue

        if user_input == "/help":
            console.print(
                "[bold cyan]Available Commands & Syntax:[/]\n"
                "  <prompt>          Compose and draw illustration or animation live in PhotoCraft\n"
                "  /improve [goal]   Add details, shading, or flesh out the currently open drawing/skeleton (alias: /refine)\n"
                "  file:<path> <msg> Use reference image(s) to inspire composition (e.g. file:/path/to/apple.png make a green apple)\n"
                "  /style            List all available artistic styles and show active style\n"
                "  /style <name>     Switch artistic style (realistic, photorealistic, dreamlike, abstract, sketchy, cartoon, painterly, cubism, pencil, 3d)\n"
                "  /model            List local & recommended models (https://ollama.com/search) with interactive selection\n"
                "  /model <name|#>   Switch active AI model on the fly by name or list number\n"
                "  /detail <1-25>    Adjust drawing detail level 1 to 25 (~10 to ~250 brushstrokes)\n"
                "  /steps <1-24>     Set animation frames count (1=static; 2-24=multi-layer animation with equal strokes/frame)\n"
                "  /play [doc|fps]   Play animation live in PhotoCraft (plays active tab or designated document/file)\n"
                "  /movie [fps]      Export all layers of open document as an MP4 movie (via magick + ffmpeg; e.g. /movie 5)\n"
                "  /docs             List all currently open document tabs in PhotoCraft\n"
                "  /loop <1-5>       Refinement loop count (1=single pass; 2-5=re-submits PNG snapshot to AI with critique instructions)\n"
                "  /export <path>    Export active document as PNG/PSD/etc.\n"
                "  /speed <sec>      Set live step delay (e.g. 0.05 for fast, 0.2 for slower)\n"
                "  /help             Display this help guide\n"
                "  /quit             Exit the program\n"
            )
            continue

        try:
            await draw_prompt(client, user_input, config)
        except (KeyboardInterrupt, asyncio.CancelledError):
            console.print("\n[dim]Drawing interrupted by user.[/]\n")
        except Exception as e:
            console.print(f"[bold red]✗ Error during drawing:[/] {e}\n")


async def async_main(args: argparse.Namespace) -> None:
    """Entry point connecting to desktop and executing prompt or REPL."""
    from photocraft_painter.models import SUGGESTED_LIBRARY_MODELS

    resolved_model_name: str | None = args.model
    resolved_provider: str | None = None
    if args.model:
        try:
            resolved_model_name, resolved_provider = resolve_model_selection(args.model, SUGGESTED_LIBRARY_MODELS)
        except ValueError:
            resolved_model_name = args.model

    provider = args.provider
    if not provider:
        if resolved_provider and resolved_provider != "ollama":
            provider = resolved_provider
        elif args.model and any(args.model.lower().startswith(p) for p in ("gpt-", "o1-", "o3-")):
            provider = "openai"
        elif args.model and any(k in args.model.lower() for k in ("gemini", "helium", "neon", "argon")):
            provider = "gemini"
        else:
            provider = os.getenv("PAINTER_PROVIDER") or "ollama"

    raw_gemini_model = getattr(args, "gemini_model", None)
    if raw_gemini_model:
        try:
            gemini_model, _ = resolve_model_selection(raw_gemini_model, SUGGESTED_LIBRARY_MODELS)
        except ValueError:
            gemini_model = raw_gemini_model
    elif provider in ("gemini", "google") and resolved_model_name:
        gemini_model = resolved_model_name
    else:
        gemini_model = os.getenv("GEMINI_MODEL") or "gemini-3.8-flash"

    openai_model = args.openai_model or (resolved_model_name if provider == "openai" and resolved_model_name else (os.getenv("OPENAI_MODEL") or "gpt-4o-mini"))
    ollama_model = resolved_model_name or (os.getenv("OLLAMA_MODEL") or "ornith-1.5:35b")

    config = PainterConfig(
        control_port=args.port,
        step_delay=args.delay,
        style=args.style,
        detail_level=args.detail,
        loop=args.loop,
        steps=getattr(args, "steps", 1),
        provider=provider,
        ollama_host=args.ollama_host or os.getenv("OLLAMA_HOST") or "http://127.0.0.1:11434",
        ollama_model=ollama_model,
        openai_api_key=args.api_key or os.getenv("OPENAI_API_KEY"),
        openai_base_url=args.base_url or os.getenv("OPENAI_BASE_URL"),
        openai_model=openai_model,
        gemini_api_key=getattr(args, "gemini_api_key", None) or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"),
        gemini_base_url=getattr(args, "gemini_base_url", None) or os.getenv("GEMINI_BASE_URL") or "https://generativelanguage.googleapis.com/v1beta/openai/",
        gemini_model=gemini_model,
    )

    # Check if PhotoCraft desktop is running
    if not is_desktop_running(config.control_host, config.control_port):
        console.print(
            f"[yellow]PhotoCraft desktop is not currently running on {config.control_host}:{config.control_port}.[/]"
        )
        should_launch = args.launch
        if not should_launch and sys.stdin.isatty():
            should_launch = Confirm.ask("Would you like to launch PhotoCraft desktop now?", default=True)

        if should_launch:
            console.print("[dim]Launching PhotoCraft desktop...[/]")
            try:
                launch_desktop(config)
                console.print("[bold green]✓[/] PhotoCraft desktop started and connected!")
            except Exception as e:
                console.print(f"[bold red]Failed to launch PhotoCraft:[/] {e}")
                console.print(
                    "\nYou can start it manually in another terminal with:\n"
                    f"  [cyan]photocraft --control {config.control_port} "
                    f"--control-token-file {config.control_token_file} "
                    f"--automation-read-root / --automation-write-root /[/]\n"
                )
                return
        else:
            console.print(
                "\nPlease start PhotoCraft in another terminal with:\n"
                f"  [cyan]photocraft --control {config.control_port} "
                f"--control-token-file {config.control_token_file} "
                f"--automation-read-root / --automation-write-root /[/]\n"
            )
            return

    # Connect to MCP bridge
    try:
        async with connect_mcp_bridge(config) as client:
            if getattr(args, "movie", None) is not None:
                from photocraft_painter.movie import check_movie_dependencies, export_document_movie
                available, missing = check_movie_dependencies()
                if not available:
                    console.print(
                        f"\n[bold red]✗ Missing dependency:[/] {' and '.join(missing)} must be installed to export movies.\n"
                    )
                    return
                fps = float(args.movie) if args.movie > 0 else 5.0
                console.print(f"[bold cyan]🎬 Exporting animation movie @ {fps:.1f} fps...[/]")
                res = await export_document_movie(client, fps=fps, output_path=getattr(args, "movie_output", None))
                if res.get("status") == "error":
                    console.print(f"[bold red]✗ Movie export failed:[/] {res.get('message')}\n")
                else:
                    console.print(f"[bold green]✓ Movie exported successfully![/] [cyan]{res.get('path')}[/]\n")
                return

            if getattr(args, "improve", None) is not None:
                print_banner(config)
                goal = args.improve or args.prompt or ""
                await improve_existing_drawing(client, goal, config)
                return

            if args.prompt:
                print_banner(config)
                await draw_prompt(client, args.prompt, config)
            else:
                await run_repl(client, config)
    except Exception as e:
        console.print(f"[bold red]MCP bridge error:[/] {e}")


def main() -> None:
    """CLI entrypoint."""
    parser = argparse.ArgumentParser(
        description="PhotoCraft Live MCP Painter - Prompt-driven drawing via bridge mode"
    )
    parser.add_argument("prompt", nargs="?", help="Direct prompt to draw immediately")
    parser.add_argument("--port", type=int, default=7878, help="PhotoCraft control port (default: 7878)")
    parser.add_argument("--delay", type=float, default=0.12, help="Animation delay between steps in seconds (default: 0.12)")
    parser.add_argument(
        "--style",
        "-s",
        type=lambda s: s.strip().lower(),
        default=(os.getenv("PAINTER_STYLE") or "realistic").strip().lower(),
        choices=list(STYLE_PRESETS.keys()),
        help=f"Overarching artistic style (choices: {', '.join(STYLE_PRESETS.keys())}; default: realistic)",
    )
    parser.add_argument(
        "--detail",
        "-d",
        type=int,
        default=5,
        choices=range(1, 26),
        metavar="1-25",
        help="Drawing detail level 1 (minimal) to 25 (ultra ~250 brushstrokes, default: 5)",
    )
    parser.add_argument(
        "--loop",
        "-l",
        type=int,
        default=int(os.getenv("PAINTER_LOOP") or "1"),
        choices=range(1, 6),
        metavar="1-5",
        help="Refinement loop count 1 to 5 (default: 1; values 2-5 re-submit rendered canvas PNG back to AI for iterative refinement)",
    )
    parser.add_argument(
        "--steps",
        "-st",
        type=int,
        default=int(os.getenv("PAINTER_STEPS") or "1"),
        choices=range(1, 25),
        metavar="1-24",
        help="Animation frames count 1 to 24 (default: 1; values > 1 generate multi-layer cel animation)",
    )
    parser.add_argument("--movie", nargs="?", const=5.0, type=float, default=None, metavar="FPS", help="Export active document as MP4 movie at specified FPS (default: 5.0) and exit")
    parser.add_argument("--movie-output", type=str, default=None, help="Custom output MP4 path for --movie")
    parser.add_argument("--improve", "-i", nargs="?", const="", default=None, metavar="GOAL", help="Improve or add details to the currently open drawing in PhotoCraft")
    parser.add_argument("--launch", action="store_true", help="Automatically launch PhotoCraft if not already running")
    parser.add_argument("--provider", type=str, choices=["ollama", "openai", "gemini", "google"], default=None, help="AI provider (default: auto/ollama)")
    parser.add_argument("--model", type=str, default=None, help="Model name tag (e.g. ornith-1.5:35b, helium, gemini-helium, gemini-4-neon, gemini-4-argon, gemini-3.8-flash, gpt-4o-mini)")
    parser.add_argument("--ollama-host", type=str, default="http://127.0.0.1:11434", help="Ollama host URL (default: http://127.0.0.1:11434)")
    parser.add_argument("--api-key", type=str, help="OpenAI API key (if using --provider openai)")
    parser.add_argument("--base-url", type=str, help="OpenAI base URL (if using --provider openai)")
    parser.add_argument("--openai-model", type=str, default=None, help="OpenAI model name (default: gpt-4o-mini)")
    parser.add_argument("--gemini-api-key", type=str, help="Google/Gemini API key (if using --provider gemini)")
    parser.add_argument("--gemini-base-url", type=str, help="Gemini base URL (default: https://generativelanguage.googleapis.com/v1beta/openai/)")
    parser.add_argument("--gemini-model", type=str, default=None, help="Gemini model name (default: gemini-3.8-flash)")

    args = parser.parse_args()
    try:
        asyncio.run(async_main(args))
    except KeyboardInterrupt:
        console.print("\n[dim]Interrupted.[/]")


if __name__ == "__main__":
    main()
