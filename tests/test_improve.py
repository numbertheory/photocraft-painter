"""Unit tests for improving or adding details to an existing drawing in PhotoCraft."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from photocraft_painter.cli import improve_existing_drawing
from photocraft_painter.composer import (
    EXISTING_DRAWING_IMPROVE_INSTRUCTION,
    _build_refinement_user_text,
    compose_refinement_with_gemini,
    plan_refinement_artwork,
)
from photocraft_painter.config import PainterConfig
from photocraft_painter.styles import get_style


def test_build_refinement_user_text_improve_existing():
    preset = get_style("realistic")
    text = _build_refinement_user_text(
        prompt="flesh out this stick figure into a knight",
        style_preset=preset,
        detail=8,
        loop_iteration=1,
        total_iterations=2,
        width=1024,
        height=768,
        improve_existing=True,
    )
    assert "EXISTING drawing" in text
    assert "1024x768" in text
    assert "flesh out this stick figure into a knight" in text
    assert "Requested Detail:" in text


def test_compose_refinement_with_gemini_sends_existing_drawing_instructions(monkeypatch, tmp_path):
    import openai

    dummy_png = tmp_path / "existing.png"
    dummy_png.write_bytes(b"\x89PNG\r\n\x1a\n")

    fake_response = MagicMock()
    fake_response.choices = [
        MagicMock(
            message=MagicMock(
                content=(
                    '{"critique": "Added armor and shading to skeleton.", '
                    '"steps": [{"cmd": "paint.stroke", "params": {"name": "Shield", '
                    '"points": [[100, 100], [150, 150]], "size": 6.0, "color": "#888888"}}]}'
                )
            )
        )
    ]
    fake_client = MagicMock()
    fake_client.chat.completions.create.return_value = fake_response
    monkeypatch.setattr(openai, "OpenAI", MagicMock(return_value=fake_client))

    cfg = PainterConfig(provider="gemini", gemini_api_key="fake-key", gemini_model="helium", detail_level=6)
    plan = compose_refinement_with_gemini(
        "turn this skeleton into a knight",
        cfg,
        current_image=dummy_png,
        loop_iteration=1,
        total_iterations=1,
        width=640,
        height=480,
        improve_existing=True,
    )
    assert plan["is_refinement"] is True
    assert plan["width"] == 640
    assert plan["height"] == 480
    call_messages = fake_client.chat.completions.create.call_args.kwargs["messages"]
    assert EXISTING_DRAWING_IMPROVE_INSTRUCTION.strip() in call_messages[0]["content"]
    user_text = call_messages[1]["content"][0]["text"]
    assert "EXISTING drawing" in user_text
    assert "640x480" in user_text


def test_plan_refinement_artwork_forwards_improve_existing(monkeypatch, tmp_path):
    import photocraft_painter.composer as composer

    dummy_png = tmp_path / "canvas.png"
    dummy_png.write_bytes(b"\x89PNG\r\n\x1a\n")

    mock_gemini = MagicMock(return_value={"title": "Improved", "steps": [{"cmd": "paint.stroke"}]})
    monkeypatch.setattr(composer, "compose_refinement_with_gemini", mock_gemini)

    cfg = PainterConfig(provider="gemini", gemini_api_key="fake-key", gemini_model="gemini-helium")
    plan, src = plan_refinement_artwork(
        "add leaves to the tree skeleton",
        cfg,
        current_image=dummy_png,
        width=900,
        height=600,
        improve_existing=True,
    )
    assert plan["title"] == "Improved"
    assert "Gemini" in src
    assert mock_gemini.call_args.kwargs["improve_existing"] is True
    assert mock_gemini.call_args.kwargs["width"] == 900
    assert mock_gemini.call_args.kwargs["height"] == 600


@pytest.mark.anyio
async def test_improve_existing_drawing_happy_path(monkeypatch, tmp_path):
    import photocraft_painter.cli as cli_mod

    dummy_png = tmp_path / "snapshot.png"
    dummy_png.write_bytes(b"\x89PNG\r\n\x1a\n")

    client = MagicMock()
    client.doc_inspect = AsyncMock(
        return_value={
            "title": "Rough Tree Sketch",
            "width": 1024,
            "height": 768,
            "layers": [{"id": 1, "name": "Background"}, {"id": 2, "name": "Sketch"}],
        }
    )
    client.capture_png = AsyncMock(return_value=dummy_png)

    mock_plan_refine = MagicMock(
        return_value=(
            {
                "title": "Tree Improved",
                "critique": "Adding foliage and bark shading",
                "steps": [{"cmd": "paint.stroke", "params": {"name": "Leaves", "points": [[10, 10], [20, 20]]}}],
            },
            "Gemini (gemini-helium) Pass 1/1",
        )
    )
    mock_execute = AsyncMock(return_value={"steps_drawn": 1, "total_steps": 1})

    monkeypatch.setattr(cli_mod, "plan_refinement_artwork", mock_plan_refine)
    monkeypatch.setattr(cli_mod, "execute_live_drawing", mock_execute)

    cfg = PainterConfig(provider="gemini", loop=1, style="pencil")
    summary = await improve_existing_drawing(client, "add lush leaves and bark texture", cfg)

    assert summary == {"steps_drawn": 1, "total_steps": 1}
    mock_plan_refine.assert_called_once()
    assert mock_plan_refine.call_args.kwargs["width"] == 1024
    assert mock_plan_refine.call_args.kwargs["height"] == 768
    assert mock_plan_refine.call_args.kwargs["improve_existing"] is True

    mock_execute.assert_called_once()
    assert mock_execute.call_args.kwargs["create_canvas"] is False
    assert mock_execute.call_args.kwargs["merge_layers"] is False
    assert not dummy_png.exists()


@pytest.mark.anyio
async def test_improve_existing_drawing_no_active_document(monkeypatch):
    import photocraft_painter.cli as cli_mod

    client = MagicMock()
    client.doc_inspect = AsyncMock(return_value={})
    client.capture_png = AsyncMock()

    mock_execute = AsyncMock()
    monkeypatch.setattr(cli_mod, "execute_live_drawing", mock_execute)

    cfg = PainterConfig(provider="none", loop=1)
    summary = await improve_existing_drawing(client, "add details", cfg)

    assert summary is None
    client.capture_png.assert_not_called()
    mock_execute.assert_not_called()


@pytest.mark.anyio
async def test_improve_existing_drawing_default_prompt_and_multi_pass(monkeypatch, tmp_path):
    import photocraft_painter.cli as cli_mod

    client = MagicMock()
    client.doc_inspect = AsyncMock(
        return_value={"name": "Skeleton.psd", "width": 800, "height": 600, "layers": [{"id": 1, "name": "Layer 1"}]}
    )

    def make_tmp_png() -> Path:
        p = tmp_path / f"snap_{make_tmp_png.count}.png"
        make_tmp_png.count += 1
        p.write_bytes(b"\x89PNG\r\n\x1a\n")
        return p

    make_tmp_png.count = 0
    client.capture_png = AsyncMock(side_effect=make_tmp_png)

    mock_plan_refine = MagicMock(
        return_value=({"title": "Polished", "steps": [{"cmd": "paint.stroke", "params": {"name": "Detail"}}]}, "Mock")
    )
    mock_execute = AsyncMock(return_value={"steps_drawn": 1, "total_steps": 1})

    monkeypatch.setattr(cli_mod, "plan_refinement_artwork", mock_plan_refine)
    monkeypatch.setattr(cli_mod, "execute_live_drawing", mock_execute)

    cfg = PainterConfig(provider="none", loop=3)
    await improve_existing_drawing(client, "", cfg)

    assert mock_plan_refine.call_count == 3
    assert mock_execute.call_count == 3
    first_prompt = mock_plan_refine.call_args_list[0].args[0]
    assert "existing drawing" in first_prompt.lower()
    assert mock_plan_refine.call_args_list[0].kwargs["loop_iteration"] == 1
    assert mock_plan_refine.call_args_list[2].kwargs["loop_iteration"] == 3
