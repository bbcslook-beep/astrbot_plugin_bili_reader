"""Bundle the settings page into a self-contained, demo-only HTML file."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VIEW = ROOT / "views" / "settings"
IMPORT = re.compile(
    r'^import\s*\{([\w,\s]+)\}\s*from\s*"\./(studio|digests|sources|explore)\.js";$', re.MULTILINE
)
POLICY = (
    '<meta http-equiv="Content-Security-Policy" content="'
    "default-src 'none'; connect-src 'none'; base-uri 'none'; form-action 'none'; "
    "style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data: blob:"
    '">'
)


def version() -> str:
    metadata = (ROOT / "metadata.yaml").read_text(encoding="utf-8")
    match = re.search(
        r"""^version:[ \t]*(['"]?)(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)\1[ \t]*$""",
        metadata,
        re.MULTILINE,
    )
    if not match:
        raise ValueError("Expected a semantic version in metadata.yaml")
    return match[2]


def replace_once(source: str, pattern: str, replacement: str) -> str:
    updated, count = re.subn(pattern, lambda _: replacement, source, flags=re.MULTILINE)
    if count != 1:
        raise ValueError(f"Expected one match for {pattern!r}, found {count}")
    return updated


def wrap_module(match: re.Match) -> str:
    names, module = match.groups()
    code = (VIEW / f"{module}.js").read_text(encoding="utf-8")
    if module == "studio":
        code = IMPORT.sub(wrap_module, code)
    exports = set(re.findall(r"^export function (\w+)\(", code, re.MULTILINE))
    required = {name.strip() for name in names.split(",") if name.strip()}
    if not required or required - exports:
        raise ValueError(f"Invalid imports from {module}.js: {required - exports}")
    code = re.sub(r"^export (?=function )", "", code, flags=re.MULTILINE)
    # Each module owns its helpers. Expose only the names imported by app.js.
    return f"const {{{names}}} = (() => {{\n{code}\nreturn {{{names}}};\n}})();"


def bundle_js(release: str) -> str:
    app = (VIEW / "app.js").read_text(encoding="utf-8")
    app = replace_once(app, r"^let bridge = .+;$", "let bridge = null;")
    app = replace_once(app, r"^const demoMode = .+;$", "const demoMode = true;")
    app = replace_once(app, r'version: "[^"]* · 演示"', f'version: "{release} · 演示"')
    # Keep data: previews and generated downloads, but omit external video links.
    app = replace_once(
        app, r"^function safeHttpUrl\(\w+\) \{[\s\S]*?^\}", 'function safeHttpUrl() { return ""; }'
    )
    if {match[2] for match in IMPORT.finditer(app)} != {"studio", "digests", "explore"}:
        raise ValueError("Missing settings module")
    app = IMPORT.sub(wrap_module, app)
    if re.search(r"^\s*(?:import|export)\b|AstrBotPlugin(?:Page|View)|</script", app, re.I | re.M):
        raise ValueError("Unresolved module, external bridge or unsafe inline script")
    if "bridge = createDemoBridge()" not in app:
        raise ValueError("Missing demo bridge initialization")
    return "(() => {\n" + app + "\n})();"


def build(release: str) -> str:
    html = (VIEW / "index.html").read_text(encoding="utf-8")
    html = replace_once(
        html, "<title>.*?</title>", f"{POLICY}\n  <title>B 站识读 · 离线演示 {release}</title>"
    )
    for name in ("style", "cinema", "studio", "sources", "explore"):
        css = (VIEW / f"{name}.css").read_text(encoding="utf-8")
        if re.search(r"""@import|</style|url\((?!\s*['"]?(?:data:|#))""", css, re.I):
            raise ValueError(f"Unresolved CSS resource or unsafe inline style in {name}.css")
        tag = f'<link rel="stylesheet" href="./{name}.css">'
        html = replace_once(html, re.escape(tag), f"<style>\n{css}\n</style>")

    script_tag = '<script type="module" src="./app.js"></script>'
    if re.search(
        r"""<link\b|<script\b|\s(?:src|srcset|href)=["'](?!#|data:)""",
        html.replace(script_tag, ""),
        re.I,
    ):
        raise ValueError("Unresolved external HTML resource")
    return replace_once(
        html, re.escape(script_tag), f'<script type="module">\n{bundle_js(release)}\n</script>'
    )


def main() -> None:
    release = version()
    content = build(release)
    path = ROOT / "dist" / f"BiliReader-{release}-preview.html"
    path.parent.mkdir(exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    print(path.relative_to(ROOT))


if __name__ == "__main__":
    main()
