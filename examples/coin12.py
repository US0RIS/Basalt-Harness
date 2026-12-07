"""Spec §5 example: validate a 12-coin decision tree exhaustively, then generate the explanation
FROM the validated tree, so the prose cannot drift from the procedure.

    python examples/coin12.py               # validate + render the reference tree
    python examples/coin12.py tree.json     # validate a tree the model produced
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness.coin import reference_tree, render_tree, validate_tree  # noqa: E402

tree = json.loads(Path(sys.argv[1]).read_text()) if len(sys.argv) > 1 else reference_tree()
ok, errors = validate_tree(tree)
if not ok:
    print(f"INVALID — {len(errors)} of 24 states fail:")
    for e in errors:
        print("  " + e)
    sys.exit(1)
print("Valid: all 24 (coin, heavy/light) states reach the correct leaf in ≤3 weighings.\n")
print(render_tree(tree))
