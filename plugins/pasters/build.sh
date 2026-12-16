#!/usr/bin/env bash
# Build dist/pasters.zip (plugin upload, Cowork) and dist/pasters.mcpb (Claude Desktop extension).
set -eu
cd "$(dirname "$(readlink -f "$0")")"
python3 -I - <<'PY'
import json, os, re, zipfile
script = "skills/export/scripts/pasters.py"
versions = {json.load(open(p))["version"] for p in (".claude-plugin/plugin.json", "desktop-extension/manifest.json")}
versions.add(re.search(r'^VERSION = "(.*)"', open(script).read(), re.M).group(1))
if len(versions) != 1:
    raise SystemExit("versions differ: %s" % sorted(versions))
os.makedirs("dist", exist_ok=True)
bundles = {
    "dist/pasters.zip": {p: p for p in (".claude-plugin/plugin.json", "skills/export/SKILL.md",
                                       "skills/export-pasters/SKILL.md", script)},
    "dist/pasters.mcpb": {"manifest.json": "desktop-extension/manifest.json", "server/pasters.py": script},
}
for out, files in bundles.items():
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, source in files.items():
            z.write(source, name)
    print(out, os.path.getsize(out), "bytes")
PY
