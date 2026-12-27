import json
import shutil
import subprocess
import unittest
from pathlib import Path
from typing import Any


SCRIPTS = Path(__file__).parent.parent / "src/adcom_analytics/web/static/js"


@unittest.skipUnless(shutil.which("node"), "needs Node.js")
class WebsiteScriptTests(unittest.TestCase):
    def run_script(self, name: str, expression: str) -> Any:
        program = (
            f"import * as script from {json.dumps((SCRIPTS / name).as_uri())};"
            f"console.log(JSON.stringify({expression}));"
        )
        done = subprocess.run(
            ["node", "--input-type=module", "--eval", program],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(done.stdout)

    def test_trophies_are_found_by_place_when_places_are_missing(self) -> None:
        results = json.dumps(
            [{"place": place, "trophies": 100 - 10 * place} for place in (1, 2, 4, 5)]
        )
        trophies = self.run_script(
            "rules.js", f"[1, 3, 4, 5, 6].map((p) => script.trophiesAt({results}, p))"
        )
        # Places 3 and 6 were not saved
        self.assertEqual(trophies, [90, None, 60, 50, None])

    def test_small_percentages_are_not_shown_as_zero(self) -> None:
        shown = self.run_script(
            "format.js",
            "[[0, 10], [1, 100000], [1, 10000], [1, 3], [3, 3]]"
            ".map(([part, whole]) => script.percent(part, whole))",
        )
        self.assertEqual(shown, ["0.00%", "<0.01%", "0.01%", "33.33%", "100.00%"])


if __name__ == "__main__":
    unittest.main()
