"""The reference selection the AI gets (`ai._reference_system`): fixed size
however many approved levels there are, the right levels picked, no API key."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ["SECRET_KEY"] = "test"
for name in ("OPENAI_API_KEY", "OPENAI_MODEL", "ADMIN_USERNAME", "ADMIN_PASSWORD"):
    os.environ[name] = ""
db_fd, db_path = tempfile.mkstemp(suffix=".db")
os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"
guide_fd, guide_path = tempfile.mkstemp(suffix=".md")
os.environ["STYLE_GUIDE_PATH"] = guide_path

from app import create_app  # noqa: E402
from app.services import ai  # noqa: E402


def level(n, root, branches):
    return (n, root.title(), {"word": root, "children": [
        {"word": b, "children": [{"word": f"{b} {i}"} for i in range(3)]} for b in branches]})


# 2000 levels: the old prompt would have been ~1.7M chars
levels = [level(n, f"THEME{n}", [f"B{n}A", f"B{n}B", f"B{n}C"]) for n in range(1, 2001)]
levels[999] = level(1000, "COFFEE", ["ESPRESSO", "LATTE", "MOCHA"])
levels[1499] = level(1500, "MORNING", ["COFFEE", "TOAST"])
levels[1499][2]["children"][0]["children"] = [{"word": "MUG"}, {"word": "BEANS"}]

with open(guide_path, "w") as fh:
    fh.write("<!-- for people only -->\n## Shape\nKeep branches uneven.\n")

app = create_app()
with app.app_context():
    ai._references.update(key=("test", 1), levels=levels)

    assert ai.style_guide() == "## Shape\nKeep branches uneven.", repr(ai.style_guide())
    plain = ai._reference_system(levels)
    assert "Keep branches uneven." in plain and "for people only" not in plain
    canon = ai._canon(levels)
    assert len(canon) == ai.CANON_SIZE and canon[0][0] == 1 and canon[-1][0] == 2000, canon[:2]

    full = ai._reference_system(levels, number=1200, focus=["coffee"])
    assert full.startswith(plain), "the canon prefix must stay byte-identical, or the prompt cache misses"
    assert len(full) < ai.REFERENCE_CHAR_BUDGET, len(full)
    near = full.split("closest to this one")[1].split("Approved levels that use")[0]
    assert "# Level 1200 " in near and "# Level 1205 " in near and "# Level 1300 " not in near, near[:300]
    related = full.split("Approved levels that use words")[1]
    assert "# Level 1000 (Coffee)" in related and "# Level 1500 (Morning)" in related
    assert "COFFEE > ESPRESSO, LATTE, MOCHA (level 1000)" in full
    assert "COFFEE > BEANS, MUG (level 1500)" in full

    # phrases are looked up whole and by their longer words
    assert ai._focus_words("Ancient Greece", "?", "") == ["ANCIENT GREECE", "ANCIENT", "GREECE"]

    # the copy check still sees every level, not just the selected ones
    index = ai._derived("branches", lambda: ai._branch_index(levels))
    copied = ai._copied_branches({"word": "B5A", "children": [
        {"word": "B5A 0"}, {"word": "B5A 1"}, {"word": "B5A 2"}]}, index)
    assert copied and "(level 5)" in copied[0], copied

    assert ai._reference_system([]) == ai.SYSTEM_PROMPT

os.close(db_fd); os.unlink(db_path)
os.close(guide_fd); os.unlink(guide_path)
print("all good")
