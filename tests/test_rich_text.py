"""Render the production JSX with React and Vite, without opening a server."""

import json
import re
import shutil
import subprocess

import pytest


@pytest.fixture(scope="module")
def rendered(repo_root):
    frontend = repo_root / "frontend"
    if not shutil.which("node") or not (frontend / "node_modules/vite").exists():
        pytest.skip("RichText rendering needs Node and the installed frontend dependencies")
    cases = {
        "dates": "2025. Data Equity\n2024. Suministros Medina",
        "numbers": "1. Python\n3. SQL\n\n1) Azure",
        "grades": "9.75/10 in Deep Learning\n9.2/10 in Spark",
        "list": "Stack:\r\n- **FastAPI**\r\n- React\r\n\r\n- Azure",
        "heading": "## **Projects**\nDetails",
        "multiline": "**Power\nBI** dashboard",
        "pending": "Uses **Python*",
        "empty": "",
        "unsafe": '- **<img src="x">**\n- [site](https://example.com)\n<script>alert(1)</script>',
    }
    script = """
        import { readFileSync } from "node:fs";
        import React from "react";
        import { renderToStaticMarkup } from "react-dom/server";
        import { createServer } from "vite";

        const vite = await createServer({
          configFile: false, appType: "custom",
          server: { middlewareMode: true, ws: false, watch: null },
          optimizeDeps: { noDiscovery: true },
        });
        try {
          const { default: RichText } = await vite.ssrLoadModule("/src/components/RichText.jsx");
          const output = {};
          for (const [name, text] of Object.entries(JSON.parse(readFileSync(0, "utf8")))) {
            const trailing = React.createElement("i", null, "cursor");
            output[name] = renderToStaticMarkup(React.createElement(RichText, { text, trailing }));
          }
          console.log(JSON.stringify(output));
        } finally {
          await vite.close();
        }
    """
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=frontend, input=json.dumps(cases), capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_years_and_decimal_grades_are_literal_text(rendered):
    assert "2025. Data Equity\n2024. Suministros Medina" in rendered["dates"]
    assert "9.75/10" in rendered["grades"] and "9.2/10" in rendered["grades"]
    assert "<ol" not in rendered["grades"]


def test_an_omitted_item_does_not_renumber_the_remaining_items(rendered):
    assert rendered["numbers"].count("<ol ") == 2
    assert '<li value="3">SQL</li>' in rendered["numbers"]


def test_blank_lines_close_lists_and_the_cursor_follows_the_last_item(rendered):
    assert rendered["list"].count("<ul ") == 2
    assert re.search(r"<strong[^>]*>FastAPI</strong>", rendered["list"])
    assert rendered["list"].endswith("Azure<i>cursor</i></li></ul></div>")


def test_markdown_emphasis_survives_headings_and_soft_breaks(rendered):
    assert re.search(r"<strong[^>]*>Projects</strong></p>", rendered["heading"])
    assert re.search(r"<strong[^>]*>Power\nBI</strong>", rendered["multiline"])
    assert "Python</strong><i>cursor</i>" in rendered["pending"]
    assert "*" not in rendered["pending"]


def test_single_cursor_even_before_the_first_token(rendered):
    assert all(markup.count("<i>cursor</i>") == 1 for markup in rendered.values())


def test_generated_html_and_markdown_links_remain_inert(rendered):
    html = rendered["unsafe"]
    assert "&lt;img" in html and "&lt;script&gt;" in html
    assert "[site](https://example.com)" in html
    assert not re.search(r"<(?:img|script|a)\b", html)
