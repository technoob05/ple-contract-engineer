# Copyright 2026 Dao Sy Duy Minh
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Contract-checked engineering agent for PLE.

The tool loop is the reference `custom-openai` engine (engine.py). This file adds
four mechanisms, each behind its own switch so that every one can be ablated:

  PLE_PREFLIGHT  the harness, not the model, inventories the workspace first
  PLE_GATE       code decides when the work is done: required deliverables must
                 exist, be non-empty and parse in their declared format
  PLE_AUDIT      one requirement-by-requirement self audit before the answer
  PLE_CLOSING    the final message lists every file produced, for rubric graders
"""

import json
import os
import re
import shlex
import sys

import engine
import taskbridge


def flag(name: str, default: str = "1") -> bool:
  return os.environ.get(name, default) not in ("0", "", "false", "off")


PREFLIGHT = flag("PLE_PREFLIGHT")
GATE = flag("PLE_GATE")
AUDIT = flag("PLE_AUDIT")
CLOSING = flag("PLE_CLOSING")
ENGINEER_PROMPT = flag("PLE_PROMPT")
GATE_ROUNDS = int(os.environ.get("PLE_GATE_ROUNDS", "3"))
AUDIT_MIN_LEFT_SEC = int(os.environ.get("PLE_AUDIT_MIN_LEFT_SEC", "900"))
MARKER = "/tmp/.ple_harness_start"

ENGINEER_SYSTEM = """You are a licensed professional engineer (structural, civil, electrical and mechanical) \
working on a project task in a Linux container. Your tools act inside it: bash (it starts in {workdir}), \
read_file, write_file and edit_file. The container has no internet access.{mcp}

Work the way a careful engineer of record works:
1. Read the whole task. Write down every deliverable (path, name, format) and every explicit requirement before \
you start. The task text is the contract: a missing deliverable scores zero however good the rest is.
2. Read the project files before choosing a method. Drawings, schedules, code excerpts and boring logs hold the \
numbers you need; do not invent inputs that a file provides. When a value is truly missing, state the assumption \
in the deliverable and why it is conservative.
3. Compute every number with code (python3 scripts saved next to the deliverables), never by hand. Carry units \
through each step and check them; convert once, at the boundary. Re-check magnitudes against engineering sense.
4. Use the code clause, table or standard the task or its files point to, and cite it where you use it.
5. Write each deliverable early, exactly at the path, name and format the task asks for, then improve it. Make \
office and binary formats (xlsx, docx, pdf, ifc, dxf) with code so they are real files of that format.
6. When the task says how the result is checked (a test, a tolerance, a format), check it that way yourself. \
Check a deliverable by parsing it back as its consumer would (open the IFC, DXF, xlsx or docx structure and walk \
it), never by searching its text: a property that exists on an element without geometry still fails the gate. \
When the task gives a contract or an example file, make your file mirror the example's structure.
7. Do not stop early. You have about {minutes} minutes; the time left is shown after your tool results.

When the work is done, answer without calling a tool: list each deliverable with its path, the key results with \
units, and the assumptions you made. That answer is graded together with your files."""

INVENTORY = r"""
cd {workdir} 2>/dev/null || exit 0
touch {marker} 2>/dev/null
echo "## Files ($(find . -type f -not -path '*/.*' | wc -l) total, largest first by folder)"
find . -type f -not -path '*/.*' -printf '%s\t%p\n' 2>/dev/null | sort -k2 | awk -F'\t' '{{printf "%9d  %s\n", $1, $2}}' | head -150
echo
echo "## Tools available"
for t in python3 pdftotext pdfinfo libreoffice soffice ifcopenshell node; do command -v $t >/dev/null 2>&1 && printf '%s ' $t; done; echo
python3 - <<'PY' 2>/dev/null
import importlib.util as u
mods = ["numpy", "pandas", "scipy", "openpyxl", "docx", "pptx", "pypdf", "fitz", "pdfplumber", "ezdxf", "ifcopenshell", "matplotlib", "reportlab", "shapely", "sympy"]
print("python modules:", " ".join(m for m in mods if u.find_spec(m)))
PY
"""

VALIDATE = r"""
import json, os, sys, zipfile, py_compile
specs, workdir, marker = json.loads(sys.argv[1]), sys.argv[2], sys.argv[3]
since = os.path.getmtime(marker) if os.path.exists(marker) else 0
roots = [workdir] + [r for r in ("/app/output", "/filesystem", "/app/files") if os.path.isdir(r) and r != workdir]
def resolve(spec):
    if spec.startswith("/"):
        return spec
    direct = os.path.join(workdir, spec)
    if os.path.exists(direct):
        return direct
    tail, hits = spec.rstrip("/"), []
    for top in roots:
        for root, dirs, files in os.walk(top):
            dirs[:] = [d for d in dirs if d not in ("node_modules", "__pycache__", ".git")]
            for name in (dirs if spec.endswith("/") else files):
                full = os.path.join(root, name)
                if full.endswith("/" + tail):
                    hits.append(full)
    return max(hits, key=os.path.getmtime) if hits else direct
members = set()
for spec in specs:
    p = resolve(spec.lstrip("!"))
    if p.lower().endswith(".zip") and os.path.isfile(p):
        try:
            members |= {n.rstrip("/").split("/")[-1] for n in zipfile.ZipFile(p).namelist()}
        except Exception:
            pass
PRODUCT_TYPES = ("IFCBUILDINGELEMENTPROXY", "IFCBUILDING(", "IFCWALL", "IFCSLAB", "IFCBEAM", "IFCCOLUMN", "IFCPIPESEGMENT",
                 "IFCDUCTSEGMENT", "IFCCABLECARRIERSEGMENT", "IFCCABLESEGMENT", "IFCFLOWSEGMENT", "IFCFLOWFITTING",
                 "IFCPIPEFITTING", "IFCCABLECARRIERFITTING", "IFCMEMBER", "IFCPLATE", "IFCFOOTING", "IFCPILE",
                 "IFCDISTRIBUTIONELEMENT", "IFCFURNISHINGELEMENT", "IFCROOF", "IFCSPACE", "IFCGEOGRAPHICELEMENT")
def split_args(body):
    args, depth, cur, quote = [], 0, "", False
    for ch in body:
        if ch == "'" : quote = not quote
        if not quote:
            if ch == "(": depth += 1
            elif ch == ")": depth -= 1
            elif ch == "," and depth == 0:
                args.append(cur.strip()); cur = ""; continue
        cur += ch
    args.append(cur.strip())
    return args
def ifc_products_without_geometry(text):
    empty = []
    for stmt in text.replace("\r", "").split(";"):
        stmt = stmt.strip().replace("\n", "")
        if not stmt.startswith("#") or "=" not in stmt: continue
        rhs = stmt.split("=", 1)[1].strip()
        head = rhs.upper()
        if not head.startswith(PRODUCT_TYPES) or "(" not in rhs: continue
        args = split_args(rhs[rhs.index("(") + 1:rhs.rindex(")")])
        if len(args) >= 7 and args[6] == "$":
            name = args[2].strip("'") if args[2] != "$" else stmt.split("=")[0].strip()
            empty.append(name)
    return empty
out = {}
for spec in specs:
    must_change = spec.startswith("!")
    name = spec.lstrip("!")
    p = resolve(name)
    if not os.path.exists(p):
        out[spec] = "ok (inside the zip)" if name.split("/")[-1] in members else "missing"; continue
    if os.path.isdir(p):
        out[spec] = "ok" if any(os.scandir(p)) else "empty folder"; continue
    if os.path.getsize(p) == 0:
        out[spec] = "empty file"; continue
    if must_change and os.path.getmtime(p) <= since:
        out[spec] = "unchanged since the task started"; continue
    ext = os.path.splitext(p)[1].lower()
    try:
        if ext in (".xlsx", ".xlsm", ".docx", ".pptx", ".zip"):
            with zipfile.ZipFile(p) as z:
                bad = z.testzip()
                if bad: raise ValueError("corrupt member " + bad)
        elif ext == ".json":
            json.load(open(p))
        elif ext == ".py":
            py_compile.compile(p, doraise=True)
        elif ext == ".pdf":
            if open(p, "rb").read(5) != b"%PDF-": raise ValueError("not a PDF")
        elif ext == ".ifc":
            text = open(p, "rb").read().decode("latin-1")
            if "ISO-10303-21" not in text[:200]: raise ValueError("no ISO-10303-21 header")
            empty = ifc_products_without_geometry(text)
            if empty:
                out[spec] = (f"{len(empty)} product(s) have no geometry (Representation is $), so IFC extraction will "
                             f"fail: {', '.join(empty[:8])}"); continue
        elif ext == ".dxf":
            if b"SECTION" not in open(p, "rb").read(4000): raise ValueError("no DXF SECTION")
        out[spec] = "ok"
    except Exception as e:
        out[spec] = "unreadable: " + str(e)[:160]
print(json.dumps(out))
"""

DELIVERABLE_EXT = (
    "zip|docx|xlsx|xlsm|pptx|pdf|md|txt|csv|json|yaml|yml|py|ifc|dxf|dwg|html|xml|png|svg"
)
PATH_RE = re.compile(
    r"(?<![\w./-])(/?(?:[\w.-]+/)*[\w.-]*[\w-]\.(?:" + DELIVERABLE_EXT + r")|/?(?:[\w.-]+/)*output/)"
    r"(?![\w/])",
    re.IGNORECASE,
)


DELIVER_VERB = re.compile(r"(?i)\b(submit|save|write|deliver|produce|create|issue|put|return)\w*\b[^.\n]{0,60}$")
INTERNAL = ("word/", "xl/", "ppt/", "docProps/")


def mentioned_paths(text: str, workdir: str) -> list[str]:
  """Paths and file names in the task text, as written; '!' marks ones the task asks to submit."""
  del workdir
  paths = []
  for m in PATH_RE.finditer(text):
    p = m.group(1)
    if "<" in p or "*" in p or p.startswith(("http", "www.") + INTERNAL) or "://" in text[max(0, m.start() - 8):m.start()]:
      continue
    if DELIVER_VERB.search(text[max(0, m.start() - 80):m.start()]):
      p = "!" + p
    if p not in paths and p.lstrip("!") not in [q.lstrip("!") for q in paths]:
      paths.append(p)
    elif p.startswith("!") and p[1:] in paths:
      paths[paths.index(p[1:])] = p
  return paths


class ContractAgent(engine.Agent):
  """engine.Agent plus preflight inventory, deliverable gate, audit and closing."""

  def __init__(self, session: taskbridge.Session):
    super().__init__(session)
    self.required: list[str] = []
    self.gate_rounds = 0
    self.audited = False
    self.has_python = True

  async def sh(self, command: str, timeout_sec: int = 120) -> str:
    try:
      r = await self.session.exec(command, timeout_sec=timeout_sec)
      return r.get("output", "") if isinstance(r, dict) else str(r)
    except taskbridge.Cancelled:
      raise
    except Exception as e:  # pylint: disable=broad-exception-caught
      return f"[harness command failed: {e}]"

  async def opening(self, instruction: str) -> str:
    workdir = self.session.workdir
    paths = mentioned_paths(instruction, workdir)
    await self.sh(f"touch {MARKER}", 30)
    if paths:
      existing = await self.check([p.lstrip("!") for p in paths])
      self.required = [
          p for p in paths
          if existing.get(p.lstrip("!")) == "missing" or p.endswith("output/")
          or (p.startswith("!") and existing.get(p.lstrip("!")) == "ok")
      ]
    await self.session.log(f"ple: {len(paths)} paths in task, {len(self.required)} to produce: {self.required[:12]}")
    if not PREFLIGHT:
      return instruction
    inventory = await self.sh(INVENTORY.format(workdir=shlex.quote(workdir), marker=MARKER), 120)
    self.has_python = "python modules:" in inventory
    note = ""
    if self.required:
      note = "\n\nFiles the task names that you must create or update:\n" + "\n".join(
          f"- {p.lstrip('!')}" for p in self.required)
    return (
        f"{instruction}\n\n---\nWorkspace inventory (made by the harness before you start):\n"
        f"{engine.clip(inventory, 12000)}{note}"
    )

  async def check(self, paths: list[str]) -> dict[str, str]:
    if not paths:
      return {}
    cmd = (
        f"python3 -c {shlex.quote(VALIDATE)} {shlex.quote(json.dumps(paths))} "
        f"{shlex.quote(self.session.workdir)} {MARKER}"
    )
    out = await self.sh(cmd, 120)
    try:
      return json.loads(out.strip().splitlines()[-1])
    except Exception:  # pylint: disable=broad-exception-caught
      states = {}
      for p in paths:
        target = p if p.startswith("/") else os.path.join(self.session.workdir, p)
        probe = await self.sh(f"test -e {shlex.quote(target.rstrip('/'))} && echo ok || echo missing", 30)
        states[p] = "ok" if probe.strip().endswith("ok") else "missing"
      return states

  async def on_answer(self, text: str) -> str | None:
    left = self.session.time_left()
    if left is not None and left < self.finish_margin + 60:
      return None
    if GATE and self.required and self.gate_rounds < GATE_ROUNDS:
      states = await self.check(self.required)
      bad = {p: s for p, s in states.items() if s != "ok"}
      if bad:
        self.gate_rounds += 1
        await self.session.log(f"ple gate round {self.gate_rounds}: {bad}")
        lines = "\n".join(f"- {p.lstrip('!')}: {s}" for p, s in bad.items())
        return (
            "The harness checked the deliverables the task names and these are not done yet:\n"
            f"{lines}\nCreate or fix each deliverable at exactly that path, then answer again with your summary. If a "
            "listed name is only an input or an example that the task does not ask you to produce, say so in one line "
            "and ignore it."
        )
    if AUDIT and not self.audited and (left is None or left > AUDIT_MIN_LEFT_SEC):
      self.audited = True
      await self.session.log("ple audit")
      return (
          "Before you finish, audit your work against the task as a reviewing engineer would:\n"
          "1. Quote each explicit requirement of the task (deliverables, fields, sheets, sections, checks, formats).\n"
          "2. For each, open the file and show the evidence that it is met (path and the value or section), or mark it "
          "UNMET.\n"
          "3. Hard constraints are all-or-nothing: a design that meets 9 of 10 scores like one that meets none. Write "
          "/tmp/work/check_constraints.py (outside the deliverable folders) with one assert per hard constraint of the task (limits, "
          "clearances, capacities, code checks, required fields), reading the values from your deliverable files, "
          "not from your memory. Run it and fix the design until every assert passes.\n"
          "4. Re-run your calculation scripts and check units and orders of magnitude of the key results.\n"
          "Fix every UNMET item and every error you find, then answer with your final summary."
      )
    return None

  async def closing(self, text: str) -> str:
    if not CLOSING:
      return text
    listing = await self.sh(
        f"cd {shlex.quote(self.session.workdir)} && find . -type f -newer {MARKER} -not -path '*/.*' "
        "-not -path '*/__pycache__/*' -printf '%s\\t%p\\n' 2>/dev/null | sort -k2 | head -80",
        60,
    )
    rows = [line.split("\t", 1) for line in listing.strip().splitlines() if "\t" in line]
    if not rows:
      return text
    files = "\n".join(f"- {p[2:] if p.startswith('./') else p} ({int(n):,} bytes)" for n, p in rows)
    return f"{text}\n\nFiles produced or changed in {self.session.workdir}:\n{files}"


if ENGINEER_PROMPT:
  engine.SYSTEM = ENGINEER_SYSTEM


async def solve(session: taskbridge.Session) -> str:
  cap = float(os.environ.get("PLE_MAX_MINUTES", "0") or 0) * 60
  if cap > 0:
    import time  # pylint: disable=g-import-not-at-top
    limit = time.monotonic() + cap
    session.deadline = limit if session.deadline is None else min(session.deadline, limit)
  print(
      f"task: workdir {session.workdir}, model {engine.MODEL}, {len(session.mcp_servers)} MCP server(s), "
      f"preflight={PREFLIGHT} gate={GATE} audit={AUDIT} closing={CLOSING} prompt={ENGINEER_PROMPT}",
      file=sys.stderr,
  )
  return await ContractAgent(session).run()
