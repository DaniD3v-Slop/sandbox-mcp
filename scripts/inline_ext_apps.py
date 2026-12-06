"""Inline the ext-apps browser bundle into settings.html so the page loads nothing."""

import re
import sys

page_path, bundle_path = sys.argv[1:]
page = open(page_path).read()
bundle = open(bundle_path).read()

exports = re.search(r"export\{([^}]*)\};?\s*$", bundle)
names = ",".join(
    f"{public}:{local}" for local, public in (item.split(" as ") for item in exports[1].split(","))
)
script = bundle[: exports.start()] + f"globalThis.ExtApps={{{names}}};"
if "</script" in script:
    sys.exit("bundle contains </script")

marker = "<!-- EXT_APPS -->"
if marker not in page:
    sys.exit(f"{marker} not found in {page_path}")
open(page_path, "w").write(page.replace(marker, f'<script type="module">{script}</script>'))
