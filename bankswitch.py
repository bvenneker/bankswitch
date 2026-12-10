#!/usr/bin/env python3
"""
Bankswitch - a small dark-themed IDE for 6502 and Z80 assembly,
that also edits Arduino sketches (.ino, C/C++). Opening an .ino file opens all
.ino and .h files of its sketch, the main sketch first.

  * Syntax colouring for 6502 and Z80 assembly, auto-detected per file
    (override via the Syntax menu; the choice is remembered per file)
  * Label panel on the right: click to jump, filter, A-Z sort, follows the cursor
  * Build (F5 / Ctrl+B) and Program (F6 / Ctrl+U): each runs a script chosen per
    source file (anywhere on disk) and streams its output into the bottom panel.
    Build > Scripts for This File (Ctrl+Shift+B) sets them; they are stored in
    ~/.config/bankswitch/scripts.json
  * Click a file:line reference in the output to jump there; error lines are
    marked in the editor gutter
  * Ctrl+click or F12 on a label: go to definition (current file, other open
    tabs, then .asm files in the same folder). Alt+Left goes back.
  * Tabs, find/replace, go to line, toggle comment, smart indent, zoom,
    session restore, reload when files change on disk

Requirements:  Python 3.9+ and PySide6       pip install PySide6

Version 1.1.0 - https://github.com/bvenneker/bankswitch
This is free and unencumbered software released into the public domain
(The Unlicense, see https://unlicense.org).
Usage:         python3 bankswitch.py [file.asm | sketch.ino ...]
"""
from __future__ import annotations

import bisect
import codecs
import faulthandler
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass
from typing import Optional

# ============================================================================
#  Language data (no Qt below this line until the GUI section)
# ============================================================================

KICK = "kick"
SJASM = "sjasm"
CPP = "cpp"
SYNTAX_NAMES = {KICK: "KickAssembler", SJASM: "SjASMPlus", CPP: "C/C++ (Arduino)"}

ASM_EXTS = (".asm", ".s", ".a", ".inc", ".i", ".z80", ".a80", ".asm65", ".kick", ".ka", ".lib")
CPP_EXTS = (".ino", ".pde", ".cpp", ".cc", ".cxx", ".c", ".h", ".hh", ".hpp")

CPP_KEYWORDS = """
alignas alignof asm auto break case catch class const constexpr const_cast continue decltype
default delete do dynamic_cast else enum explicit export extern false final for friend goto if
inline mutable namespace new noexcept nullptr operator override private protected public
register reinterpret_cast return sizeof static static_assert static_cast struct switch template
this throw true try typedef typeid typename union using virtual volatile while
""".split()
CPP_TYPES = """
void bool boolean byte char short int long float double signed unsigned word size_t String
int8_t uint8_t int16_t uint16_t int32_t uint32_t int64_t uint64_t
""".split()
CPP_NOT_FUNC = set("""
if for while switch return sizeof catch do else case new delete throw alignof decltype typeid
static_assert defined
""".split()) | set(CPP_TYPES)

MOS6502 = """
adc and asl bcc bcs beq bit bmi bne bpl brk bvc bvs clc cld cli clv cmp cpx cpy
dec dex dey eor inc inx iny jmp jsr lda ldx ldy lsr nop ora pha php pla plp rol
ror rti rts sbc sec sed sei sta stx sty tax tay tsx txa txs tya
ahx alr anc anc2 arr axs dcp isc las lax rla rra sax sbc2 sha shx shy slo sre tas xaa
bra phx phy plx ply stz trb tsb
""".split()

Z80 = """
adc add and bit call ccf cp cpd cpdr cpi cpir cpl daa dec di djnz ei ex exa exx
halt im in inc ind indr ini inir jp jr ld ldd lddr ldi ldir neg nop or otdr otir
out outd outi pop push res ret reti retn rl rla rlc rlca rld rr rra rrc rrca rrd
rst sbc scf set sla sll sli sra srl sub xor
ldix ldws ldirx lddx lddrx ldpirx outinb mul swapnib mirror nextreg pixeldn
pixelad setae test bsla bsra bsrl bsrf brlc
""".split()

Z80_REGS = """
af bc de hl sp ix iy ixh ixl iyh iyl hx lx hy ly xh xl yh yl a b c d e h l i r
nz nc po pe z p m
""".split()

SJASM_DIRECTIVES = """
org disp ent phase dephase unphase align assert block byte db defb dc defm dm
defs ds defw dw dword dd word d24 dz abyte abytec abytez end equ defl export
include incbin inchob inctrd insert binary module endmodule struct ends macro
endm rept endr dup edup while endw if ifn ifdef ifndef ifused ifnused else
elseif endif define undefine device slot page savebin savesna savetap savenex
savetrd savedev emptytrd emptytap labelslist lua endlua output outend fpos
display shellexec opt cspectmap bplist setbp setbreakpoint size textarea endt
mmu encoding defarray tapout tapend sldopt relocate_start relocate_end hex dg
defg dh defh undefine includelua
""".split()

KICK_PREPROC = "importonce importif import if elif else endif define undef".split()

MOS6502_SET = set(MOS6502)
Z80_SET = set(Z80)
SJ_DIRSET = set(SJASM_DIRECTIVES)
ALL_MNEMONICS = MOS6502_SET | Z80_SET


def _alt(words):
    return "|".join(sorted((re.escape(w) for w in set(words)), key=len, reverse=True))


# (regex, token kind, group) - applied in order, first match claims the chars
KICK_RULES = [
    (re.compile(r"#(?:%s)\b" % _alt(KICK_PREPROC)), "preproc", 0),
    (re.compile(r"^\s*((?:!?[A-Za-z_]\w*|!)\s*:)(?!:)"), "label", 1),
    (re.compile(r"(?<![\w)\]])\.[A-Za-z_]\w*"), "directive", 0),
    (re.compile(r"(?i)\b(?:%s)(?:\.[a-z]+)?\b" % _alt(MOS6502)), "mnemonic", 0),
    (re.compile(r"^\s*(\*)(?=\s*=)"), "directive", 1),
    (re.compile(r"#?[<>]?(?:\$[0-9A-Fa-f]+|%[01]+|\b\d+(?:\.\d+)?)\b"), "number", 0),
    (re.compile(r"#[<>]?"), "number", 0),
    (re.compile(r"(?<=,)\s*([xyXY])\b"), "register", 1),
    (re.compile(r"!\w*[+-]+"), "label", 0),
    (re.compile(r"\b[A-Za-z_]\w*(?=\s*\()"), "call", 0),
]

SJASM_RULES = [
    (re.compile(r"^[A-Za-z_.@][\w.?!@#]*:?|^\d+:?"), "label0", 0),
    (re.compile(r"(?i)(?<![\w.])\.?(?:%s)\b" % _alt(SJASM_DIRECTIVES)), "directive", 0),
    (re.compile(r"(?i)\b(?:%s)\b" % _alt(Z80)), "mnemonic", 0),
    (re.compile(r"(?i)\baf'|\b(?:%s)\b" % _alt(Z80_REGS)), "register", 0),
    (re.compile(r"(?i)(?:\$|#|0x)[0-9a-f]+\b|(?:%|0b)[01_]+\b|\b[0-9][0-9a-f]*h\b|\b[01]+b\b|\b\d+\b"),
     "number", 0),
    (re.compile(r"\$(?![0-9A-Fa-f])"), "directive", 0),
]


CPP_RULES = [
    (re.compile(r"^\s*#\s*[A-Za-z_]+"), "preproc", 0),
    (re.compile(r"(?<=include)\s*(<[^>]*>)"), "string", 1),
    (re.compile(r"\b(?:%s)\b" % _alt(CPP_KEYWORDS)), "keyword", 0),
    (re.compile(r"\b(?:%s|\w+_t)\b" % _alt(CPP_TYPES)), "type", 0),
    (re.compile(r"(?i)\b0x[0-9a-f']+[ul]*\b|\b0b[01']+[ul]*\b|\b\d[\d']*(?:\.\d*)?(?:e[+-]?\d+)?[ful]*\b"),
     "number", 0),
    (re.compile(r"\b[A-Z_][A-Z0-9_]{2,}\b"), "constant", 0),
    (re.compile(r"\b[A-Za-z_]\w*(?=\s*\()"), "function", 0),
]
RULES = {KICK: KICK_RULES, SJASM: SJASM_RULES, CPP: CPP_RULES}


def scan_line(text: str, state: int, syntax: str):
    """Split one line into code / string / comment spans.

    state 1 means the line starts inside a /* */ block comment.
    Returns (spans, new_state); spans are (start, end, kind)."""
    spans = []
    n = len(text)
    i = 0
    code_start = 0
    if state == 1:
        end = text.find("*/")
        if end < 0:
            return [(0, n, "comment")], 1
        spans.append((0, end + 2, "comment"))
        i = code_start = end + 2

    def flush(upto):
        if upto > code_start:
            spans.append((code_start, upto, "code"))

    while i < n:
        c = text[i]
        if c == "/" and text.startswith("/*", i):
            flush(i)
            end = text.find("*/", i + 2)
            if end < 0:
                spans.append((i, n, "comment"))
                return spans, 1
            spans.append((i, end + 2, "comment"))
            i = code_start = end + 2
            continue
        if (c == "/" and text.startswith("//", i)) or (c == ";" and syntax == SJASM):
            flush(i)
            spans.append((i, n, "comment"))
            return spans, 0
        if c in "\"'":
            # ex af,af'  is not a string
            if c == "'" and syntax == SJASM and text[max(0, i - 2):i].lower() == "af":
                i += 1
                continue
            j = i + 1
            while j < n and text[j] != c:
                j += 2 if text[j] == "\\" else 1
            j = min(j + 1, n)
            flush(i)
            spans.append((i, j, "string"))
            i = code_start = j
            continue
        i += 1
    flush(n)
    return spans, 0


def tokenize(text: str, state: int, syntax: str):
    """Return ([(start, length, kind)], new_state) for syntax colouring."""
    spans, new_state = scan_line(text, max(state, 0), syntax)
    rules = RULES.get(syntax, KICK_RULES)
    taken = bytearray(len(text))
    tokens = []
    for s, e, kind in spans:
        if kind != "code":
            tokens.append((s, e - s, kind))
            continue
        for rx, k, grp in rules:
            for m in rx.finditer(text, s, e):
                a, b = m.span(grp)
                if a >= b or any(taken[a:b]):
                    continue
                if k == "label0":
                    tok = text[a:b]
                    bare = tok.rstrip(":").lower().lstrip(".")
                    if not tok.endswith(":") and bare in SJ_DIRSET:
                        k2 = "directive"
                    elif not tok.endswith(":") and bare in Z80_SET:
                        k2 = "mnemonic"
                    else:
                        k2 = "label"
                else:
                    k2 = k
                tokens.append((a, b - a, k2))
                taken[a:b] = b"\x01" * (b - a)
    return tokens, new_state


def code_lines(lines, syntax):
    """Yield (line_no, text) with comments and string contents blanked out."""
    state = 0
    for no, line in enumerate(lines):
        spans, state = scan_line(line, state, syntax)
        if len(spans) == 1 and spans[0][2] == "code":
            yield no, line
            continue
        chars = list(line)
        for s, e, k in spans:
            if k != "code":
                for i in range(s, e):
                    chars[i] = " "
        yield no, "".join(chars)


BRACKETS = {"(": ")", "[": "]", "{": "}"}
CLOSERS = {v: k for k, v in BRACKETS.items()}


def mask_code(text: str, syntax: str) -> str:
    """The text with comments and strings blanked out (same length), so that
    brackets inside them are ignored."""
    return "\n".join(code for _n, code in code_lines(text.split("\n"), syntax))


def find_bracket_match(masked: str, pos: int):
    """Bracket next to the cursor and its partner -> (bracket_pos, match_pos or None).

    Looks at the character before the cursor first, then the one after it.
    Returns None when the cursor is not next to a bracket (outside strings/comments)."""
    for p in (pos - 1, pos):
        if 0 <= p < len(masked) and (masked[p] in BRACKETS or masked[p] in CLOSERS):
            break
    else:
        return None
    ch = masked[p]
    if ch in BRACKETS:
        other, step, end = BRACKETS[ch], 1, len(masked)
    else:
        other, step, end = CLOSERS[ch], -1, -1
    depth = 0
    for i in range(p, end, step):
        c = masked[i]
        if c == ch:
            depth += 1
        elif c == other:
            depth -= 1
            if depth == 0:
                return p, i
    return p, None


@dataclass
class Label:
    name: str
    line: int            # 0-based
    kind: str            # label, local, const, macro, function, namespace, struct
    parent: Optional[str] = None

    @property
    def full_name(self) -> str:
        if self.parent and self.name.startswith("."):
            return self.parent + self.name
        if self.parent:
            return self.parent + "::" + self.name
        return self.name


KICK_LABEL_RE = re.compile(r"^\s*([A-Za-z_]\w*)\s*:(?!:)")
KICK_DECL_RE = re.compile(
    r"^\s*\.(label|const|macro|pseudocommand|function|namespace|filenamespace)\s+(@?[A-Za-z_]\w*)")
KICK_DECL_KINDS = {"label": "const", "const": "const", "macro": "macro", "pseudocommand": "macro",
                   "function": "function", "namespace": "namespace", "filenamespace": "namespace"}
SJ_COL0_RE = re.compile(r"^([A-Za-z_.@][\w.?!@#]*)(:?)\s*(\S*)")
SJ_DECL_RE = re.compile(r"(?i)^\s*\.?(macro|module|struct)\s+([A-Za-z_.@][\w.?!@#]*)")
SJ_DECL_KINDS = {"macro": "macro", "module": "namespace", "struct": "struct"}


CPP_DEFINE_RE = re.compile(r"^\s*#\s*define\s+([A-Za-z_]\w*)")
CPP_TYPE_RE = re.compile(
    r"^\s*(?:typedef\s+)?(class|struct|union|enum(?:\s+(?:class|struct))?|namespace)\s+([A-Za-z_]\w*)(.*)$")
CPP_NAME_BEFORE_PAREN_RE = re.compile(r"((?:\w+::)*~?[A-Za-z_]\w*)\s*$")
CPP_PRE_RE = re.compile(r"[\w\s:<>,*&~]*")


def _split_function_header(line):
    """'int Foo::bar(int x) {' -> ('int ', 'Foo::bar', 'int x) {') or None.  Linear time."""
    paren = line.find("(")
    if paren < 0:
        return None
    m = CPP_NAME_BEFORE_PAREN_RE.search(line, 0, paren)
    if not m:
        return None
    pre = line[:m.start()]
    if not CPP_PRE_RE.fullmatch(pre):
        return None
    return pre, m.group(1), line[paren + 1:]
CPP_TRAILING_RE = re.compile(r"\b(?:const|override|final|noexcept|volatile)\b")


def _close_paren(text):
    """Index of the ')' that closes an already-open '(' in text, or -1."""
    depth = 1
    for i, c in enumerate(text):
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _parse_cpp(lines):
    """Functions, classes/structs/enums and #defines of a C/C++/Arduino file."""
    code = [c for _n, c in code_lines(lines, CPP)]
    labels = []
    stack: list = []            # open scopes: (kind, name), kind = class / namespace / func / block
    pending = None              # declaration waiting for its '{'
    skip_until = -1
    n = len(code)
    for i, line in enumerate(code):
        s = line.strip()
        top = all(k in ("class", "namespace") for k, _ in stack)
        cls = next((nm for k, nm in reversed(stack) if k == "class"), None)
        if top and s and i > skip_until:
            m = CPP_DEFINE_RE.match(line)
            mt = CPP_TYPE_RE.match(line) if not m else None
            if m:
                labels.append(Label(m.group(1), i, "const"))
            elif s.startswith("#"):
                pass
            elif re.match(r"^\s*extern\b[^(]*\{", line):
                pending = ("namespace", None)
            elif mt and "(" not in mt.group(3).split("{")[0] and ("{" in mt.group(3) or ";" not in mt.group(3)):
                word, name = mt.group(1), mt.group(2)
                if word == "namespace":
                    labels.append(Label(name, i, "namespace"))
                    pending = ("namespace", name)
                else:
                    labels.append(Label(name, i, "struct", cls))
                    pending = ("class" if not word.startswith("enum") else "block", name)
            else:
                joined, j = line, i
                while joined.count("(") > joined.count(")") and j + 1 < n and j - i < 8:
                    j += 1
                    joined += " " + code[j]
                header = _split_function_header(joined)
                if header:
                    pre, name, rest = header
                    base = name.split("::")[-1].lstrip("~")
                    pre_words = set(re.findall(r"\w+", pre))
                    close = _close_paren(rest)
                    ok = (base not in CPP_NOT_FUNC and close >= 0 and "=" not in pre
                          and not pre_words & {"return", "else", "new", "delete", "case", "goto", "throw"}
                          and (pre.strip() or "::" in name or cls is not None))
                    if ok:
                        after = rest[close + 1:].strip()
                        body = "{" in after or after.startswith(":")
                        if not body and not after.startswith((";", ",", "=", ")")):
                            tail = CPP_TRAILING_RE.sub("", after).strip()
                            if tail == "" or tail.startswith("->"):
                                k = j + 1
                                while k < n and not code[k].strip():
                                    k += 1
                                body = k < n and code[k].strip().startswith(("{", ":"))
                        if body:
                            labels.append(Label(name, i, "function", cls))
                            pending = ("func", name)
                            skip_until = j
        for c in line:
            if c == "{":
                stack.append(pending or ("block", None))
                pending = None
            elif c == "}":
                if stack:
                    stack.pop()
    return labels


def parse_labels(text: str, syntax: str) -> list:
    lines = text.split("\n")
    if syntax == CPP:
        return _parse_cpp(lines)
    labels = []
    if syntax == KICK:
        for no, code in code_lines(lines, syntax):
            m = KICK_DECL_RE.match(code)
            if m:
                labels.append(Label(m.group(2), no, KICK_DECL_KINDS[m.group(1)]))
                continue
            m = KICK_LABEL_RE.match(code)
            if m:
                labels.append(Label(m.group(1), no, "label"))
        return labels

    parent = None
    for no, code in code_lines(lines, syntax):
        m = SJ_DECL_RE.match(code)
        if m:
            labels.append(Label(m.group(2), no, SJ_DECL_KINDS[m.group(1).lower()]))
            continue
        m = SJ_COL0_RE.match(code)
        if not m:
            continue
        name, colon, nxt = m.group(1), m.group(2), m.group(3).lower()
        bare = name.lower().lstrip(".")
        if not colon and (bare in SJ_DIRSET or bare in Z80_SET):
            continue                       # a directive/instruction written in column 0
        nxt_b = nxt.lstrip(".")
        is_local = name.startswith(".")
        if nxt_b in ("equ", "defl") or nxt.startswith("="):
            labels.append(Label(name, no, "const", parent if is_local else None))
        elif nxt_b == "macro":
            labels.append(Label(name, no, "macro"))
        elif nxt_b == "struct":
            labels.append(Label(name, no, "struct"))
        elif is_local:
            labels.append(Label(name, no, "local", parent))
        else:
            labels.append(Label(name, no, "label"))
            parent = name.lstrip("@")
    return labels


def enclosing_parent(labels, line):
    parent = None
    for lab in labels:
        if lab.line > line:
            break
        if lab.kind == "label":
            parent = lab.name.lstrip("@")
    return parent


def find_definition(labels, word: str, line: Optional[int] = None) -> Optional[Label]:
    word = word.strip().rstrip(":")
    if not word:
        return None
    if word.startswith("."):                       # Z80 local label
        parent = enclosing_parent(labels, line) if line is not None else None
        for lab in labels:
            if lab.name == word and lab.parent == parent:
                return lab
        for lab in labels:
            if lab.name == word:
                return lab
        return None
    w = word.lstrip("@")
    for lab in labels:
        if lab.name.lstrip("@") == w or lab.full_name == w:
            return lab
    for lab in labels:                              # C++: Class::method
        if "::" in lab.name and lab.name.rsplit("::", 1)[1] == w:
            return lab
    if "." in w:                                    # module.label / parent.local / ns.label
        head, tail = w.split(".", 1)[0], w.rsplit(".", 1)[1]
        for lab in labels:
            if lab.name == "." + tail and lab.parent == head:
                return lab
        for cand in (tail, head):
            for lab in labels:
                if lab.name.lstrip("@") == cand:
                    return lab
    return None


def _is_word_char(c: str) -> bool:
    return c.isalnum() or c in "_.@?"


def word_at(line: str, col: int):
    """Identifier around column col: (word, start, end)."""
    if not line:
        return "", col, col
    col = max(0, min(col, len(line)))
    s = col
    while s > 0 and _is_word_char(line[s - 1]):
        s -= 1
    e = col
    while e < len(line) and _is_word_char(line[e]):
        e += 1
    word = line[s:e].rstrip(".?")
    if word and word[0].isdigit():
        return "", col, col
    return word, s, s + len(word)


def detect_syntax(path: Optional[str], text: str) -> str:
    ext = os.path.splitext(path or "")[1].lower()
    if ext in CPP_EXTS:
        return CPP
    if ext in (".z80", ".a80"):
        return SJASM
    if ext in (".kick", ".ka", ".asm65"):
        return KICK
    sample = text[:200000]
    k = len(re.findall(
        r"(?im)^\s*(?:[\w!]+:)?\s*(?:lda|sta|ldx|ldy|stx|sty|jsr|rts|bne|beq|bcc|bcs|inx|iny|dex|dey|"
        r"sei|cli|cmp|tax|txa|inc|dec)\b(?!\s*[(]?\s*(?:hl|ix|iy|bc|de|a\b))", sample))
    z = len(re.findall(
        r"(?im)^\s*(?:[A-Za-z_.@][\w.@]*:?\s+)?(?:ld|jp|jr|call|djnz|push|pop|ldir|exx|ret|halt|out)\b",
        sample))
    k += 5 * len(re.findall(r"(?m)^\s*(?:\.pc\b|\*\s*=|#import|BasicUpstart|\.byte\b|\.text\b)", sample))
    z += 5 * len(re.findall(
        r"(?im)^\s*(?:device|org|defb|defw|savesna|savetap|savenex|output|db|dw)\b", sample))
    z += len(re.findall(r"(?m)^\s*;", sample))
    k += len(re.findall(r"(?m)^\s*//", sample))
    return SJASM if z > k else KICK


TAB_WIDTH = 4                 # fixed: tabs are always converted to 4-column spaces
INDENT = " " * TAB_WIDTH


# Locations in build output -------------------------------------------------
LOC_PATTERNS = [
    re.compile(r'File "(?P<file>[^"]+)", line (?P<line>\d+)'),                           # Python traceback
    re.compile(r"(?P<file>[^\s:()\"'<>]+)\((?P<line>\d+)(?:,(?P<col>\d+))?\)"),          # Z80 assembler: f.asm(12):
    re.compile(r"\((?P<file>[^()]+?)\s+(?P<line>\d+):(?P<col>\d+)\)"),                  # 6502 assembler: (f.asm 12:5)
    re.compile(r"at line (?P<line>\d+), column (?P<col>\d+) in (?P<file>.+?)\s*$"),      # 6502 assembler (older format)
    re.compile(r"(?P<file>[^\s:()\"'<>]+):(?P<line>\d+)(?::(?P<col>\d+))?"),             # generic f.asm:12:5
]
# CSI sequences (colours, cursor moves), OSC sequences (titles, hyperlinks), other short escapes
ESCAPE_RE = re.compile(r"\x1b\[([0-9;:?]*)([@-~])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Za-z]|\x1b[=>78DEMc]")

# ANSI colours 0-15, tuned to the dark theme
ANSI_PALETTE = [
    "#3f444c", "#e06c75", "#98c379", "#e5c07b", "#61afef", "#c678dd", "#56b6c2", "#d4d7dd",
    "#7f848e", "#ff7b86", "#b5e890", "#ffd68a", "#82c4ff", "#e09bf0", "#7fd8e3", "#ffffff",
]
ANSI_RESET = (None, None, False, False, False, False)     # fg, bg, bold, dim, italic, underline


def ansi_256(n: int) -> str:
    if n < 16:
        return ANSI_PALETTE[n]
    if n < 232:
        n -= 16
        levels = (0, 95, 135, 175, 215, 255)
        return "#%02x%02x%02x" % (levels[n // 36], levels[(n // 6) % 6], levels[n % 6])
    g = 8 + 10 * (n - 232)
    return "#%02x%02x%02x" % (g, g, g)


def _apply_sgr(params: str, state):
    fg, bg, bold, dim, italic, under = state
    codes = [int(c) if c.isdigit() else 0 for c in re.split("[;:]", params)] if params else [0]
    i = 0
    while i < len(codes):
        c = codes[i]
        if c == 0:
            fg, bg, bold, dim, italic, under = ANSI_RESET
        elif c == 1:
            bold = True
        elif c == 2:
            dim = True
        elif c == 3:
            italic = True
        elif c == 4:
            under = True
        elif c == 22:
            bold = dim = False
        elif c == 23:
            italic = False
        elif c == 24:
            under = False
        elif 30 <= c <= 37:
            fg = ANSI_PALETTE[c - 30]
        elif 90 <= c <= 97:
            fg = ANSI_PALETTE[c - 90 + 8]
        elif c == 39:
            fg = None
        elif 40 <= c <= 47:
            bg = ANSI_PALETTE[c - 40]
        elif 100 <= c <= 107:
            bg = ANSI_PALETTE[c - 100 + 8]
        elif c == 49:
            bg = None
        elif c in (38, 48) and i + 1 < len(codes):
            color = None
            if codes[i + 1] == 5 and i + 2 < len(codes):
                color = ansi_256(max(0, min(255, codes[i + 2])))
                i += 2
            elif codes[i + 1] == 2 and i + 4 < len(codes):
                r, g, b = (max(0, min(255, v)) for v in codes[i + 2:i + 5])
                color = "#%02x%02x%02x" % (r, g, b)
                i += 4
            if c == 38:
                fg = color
            else:
                bg = color
        i += 1
    return (fg, bg, bold, dim, italic, under)


def parse_ansi(text: str, state=ANSI_RESET):
    """Split text with ANSI escapes into [(plain_text, style)] and return the style at the end.

    style = (fg, bg, bold, dim, italic, underline); fg/bg are '#rrggbb' or None."""
    segments = []
    pos = 0
    for m in ESCAPE_RE.finditer(text):
        if m.start() > pos:
            segments.append((text[pos:m.start()], state))
        if m.group(2) == "m":                     # SGR = colours/attributes; everything else ignored
            state = _apply_sgr(m.group(1) or "", state)
        pos = m.end()
    if pos < len(text):
        segments.append((text[pos:], state))
    return segments, state


def parse_location(text: str, cwd):
    """Find a file/line reference in an output line -> (path, line1, col1) or None.

    cwd is a folder or a list of folders that relative paths are tried against."""
    dirs = [cwd] if isinstance(cwd, str) else [d for d in cwd if d]
    for rx in LOC_PATTERNS:
        for m in rx.finditer(text):
            f = m.group("file").strip()
            candidates = [f] if os.path.isabs(f) else [os.path.join(d, f) for d in dirs]
            for path in candidates:
                if os.path.isfile(path):
                    col = m.groupdict().get("col")
                    return os.path.normpath(path), int(m.group("line")), int(col) if col else 1
    return None


def classify_output_line(text: str) -> str:
    low = text.lower()
    if re.search(r"\b(error|fatal|failed|exception)\b|error:", low):
        return "error"
    if "warning" in low:
        return "warning"
    return "normal"


PREFERRED_SCRIPTS = ("build.py", "make.py", "compile.py", "assemble.py")


def build_script_candidates(folder: str, exclude=()):
    try:
        return sorted(n for n in os.listdir(folder)
                      if n.endswith(".py") and n not in exclude and os.path.isfile(os.path.join(folder, n)))
    except OSError:
        return []


def pick_build_script(names, saved=None):
    if saved in names:
        return saved
    if len(names) == 1:
        return names[0]
    for p in PREFERRED_SCRIPTS:
        if p in names:
            return p
    return None


PROGRAM_SCRIPTS = ("program.py", "upload.py", "flash.py", "burn.py")
ACTIONS = ("build", "program")


def expand_args(template: str, src: str):
    """Split an argument template and fill in {file} {dir} {name} {base}."""
    values = {
        "{file}": src,
        "{dir}": os.path.dirname(src),
        "{name}": os.path.basename(src),
        "{base}": os.path.splitext(os.path.basename(src))[0],
    }
    try:
        parts = shlex.split(template or "")
    except ValueError:
        parts = (template or "").split()
    out = []
    for part in parts:
        for key, val in values.items():
            part = part.replace(key, val)
        out.append(part)
    return out


APP_NAME = "Bankswitch"
APP_VERSION = "1.1.0"
APP_URL = "https://github.com/bvenneker/bankswitch"
APP_ID = "bankswitch"
OLD_APP_ID = "asmide"          # earlier name: its settings are taken over once


def config_dir(app_id: str = APP_ID) -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, app_id)


class ScriptConfig:
    """Per-source-file build/program script settings, kept in ~/.config/bankswitch/scripts.json.

    {"version": 1, "files": {"/abs/main.asm": {"build":   {"script": ..., "args": ..., "cwd": "source"},
                                                "program": {...}}}}"""

    def __init__(self, path: Optional[str] = None):
        self.path = path or os.path.join(config_dir(), "scripts.json")
        self.files: dict = {}
        source = self.path
        old = os.path.join(config_dir(OLD_APP_ID), "scripts.json")
        if path is None and not os.path.exists(self.path) and os.path.exists(old):
            source = old                    # first start after the rename: read the old file
        try:
            with open(source, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and isinstance(data.get("files"), dict):
                self.files = data["files"]
        except (OSError, ValueError):
            pass

    def get(self, src: str, action: str) -> Optional[dict]:
        entry = self.files.get(src, {}).get(action)
        return dict(entry) if isinstance(entry, dict) and entry.get("script") else None

    def set(self, src: str, action: str, entry: Optional[dict]):
        cfg = self.files.setdefault(src, {})
        if entry and entry.get("script"):
            cfg[action] = {"script": entry["script"], "args": entry.get("args", ""),
                           "cwd": entry.get("cwd", "source")}
        else:
            cfg.pop(action, None)
        if not cfg:
            self.files.pop(src, None)

    def sibling(self, src: str, action: str) -> Optional[dict]:
        """Settings of another file in the same folder (handy for included files)."""
        folder = os.path.dirname(src)
        for other in sorted(self.files):
            if other != src and os.path.dirname(other) == folder:
                entry = self.get(other, action)
                if entry:
                    return entry
        return None

    def copy(self, old: str, new: str):
        if old in self.files:
            self.files[new] = json.loads(json.dumps(self.files[old]))

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "files": self.files}, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, self.path)


def decode_bytes(raw: bytes):
    """-> (text with \\n newlines, encoding, newline)"""
    try:
        text, enc = raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        text, enc = raw.decode("latin-1"), "latin-1"
    newline = "\r\n" if "\r\n" in text else "\n"
    return text.replace("\r\n", "\n").replace("\r", "\n"), enc, newline


# ---------------------------------------------------------------------------
#  Serial monitor (pure logic, no Qt)
# ---------------------------------------------------------------------------
try:
    import serial                       # pyserial
    import serial.tools.list_ports
    HAVE_SERIAL = True
except ImportError:                     # the rest of Bankswitch works without it
    serial = None
    HAVE_SERIAL = False

BAUD_RATES = (300, 1200, 2400, 4800, 9600, 19200, 38400, 57600, 74880, 115200,
              230400, 250000, 460800, 500000, 921600, 1000000, 2000000)
LINE_ENDINGS = (("No line ending", ""), ("Newline", "\n"), ("Carriage return", "\r"),
                ("Both NL & CR", "\r\n"))
# USB vendor IDs of the USB-serial chips found on ESP32 boards
ESP32_USB_VIDS = {0x303A: "Espressif", 0x10C4: "CP210x", 0x1A86: "CH340/CH9102", 0x0403: "FTDI"}
SERIAL_JUNK_RE = re.compile("[\x00-\x08\x0b-\x1f\x7f\ufffd]")     # keeps \t and \n
THEME_DIM = "#6c7380"                 # same as THEME["fg_dim"]
SERIAL_TIMESTAMP_COLOR = "#8ec7f5"    # light blue
SERIAL_PARTIAL_ESC_RE = re.compile(r"\x1b(?:\[[0-9;:?]*)?$")


def pyserial_hint() -> str:
    """How to get pyserial for the Python that is running Bankswitch right now."""
    exe = sys.executable
    if getattr(sys, "frozen", False):
        return ("This packaged Bankswitch was built without pyserial.\n"
                "Rebuild it with the latest build-appimage.sh (or build-macos.sh).")
    if sys.prefix != sys.base_prefix:                       # a virtual environment
        return f"Install it with:\n    {exe} -m pip install pyserial\nand restart Bankswitch."
    if sys.platform.startswith("linux"):
        return (f"Bankswitch is running with the system Python ({exe}).\n"
                "Install it with:\n    sudo apt install python3-serial\nand restart Bankswitch.")
    return f"Install it with:\n    {exe} -m pip install pyserial\nand restart Bankswitch."


def describe_ports(infos):
    """pyserial port infos -> [(device, label, likely_esp32)], ESP32-like boards first."""
    out = []
    for p in infos:
        dev = p.device
        vid = getattr(p, "vid", None)
        if vid is None and (re.match(r"/dev/ttyS\d+$", dev) or "Bluetooth" in dev or "debug-console" in dev):
            continue                                    # built-in / Bluetooth ports, never a board
        desc = (getattr(p, "description", "") or "").strip()
        if desc in ("n/a", dev, os.path.basename(dev)):
            desc = ""
        is_esp = vid in ESP32_USB_VIDS
        label = dev + (f"  \u2013  {desc}" if desc else "")
        if is_esp:
            label += "  (likely ESP32)"
        out.append((dev, label, is_esp))
    out.sort(key=lambda t: (not t[2], t[0]))
    return out


class SerialStream:
    """Turns raw bytes from the port into styled text segments for the monitor.

    Handles UTF-8 split over reads, CR/LF, ANSI colours (also when a colour code is
    split over two reads), garbage bytes after a reset, and optional timestamps."""

    def __init__(self):
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.pending = ""
        self.ansi = ANSI_RESET
        self.at_line_start = True

    def feed(self, data: bytes, timestamps: bool = False, now=None):
        text = self.pending + self.decoder.decode(data)
        m = SERIAL_PARTIAL_ESC_RE.search(text)
        if m:                                   # colour code cut in half: wait for the rest
            self.pending, text = text[m.start():], text[:m.start()]
        else:
            self.pending = ""
        text = text.replace("\r\n", "\n").replace("\r", "")
        segments, self.ansi = parse_ansi(text, self.ansi)
        out = []
        stamp_style = (SERIAL_TIMESTAMP_COLOR, None, False, False, False, False)
        for seg, style in segments:
            seg = SERIAL_JUNK_RE.sub("", seg)
            if not seg:
                continue
            if not timestamps:
                out.append((seg, style))
                self.at_line_start = seg.endswith("\n")
                continue
            for piece in re.split(r"(?<=\n)", seg):
                if not piece:
                    continue
                if self.at_line_start:
                    t = now if now is not None else time.time()
                    out.append((time.strftime("%H:%M:%S", time.localtime(t)) + ".%03d  " % int(t % 1 * 1000),
                                stamp_style))
                out.append((piece, style))
                self.at_line_start = piece.endswith("\n")
        return out


# ---------------------------------------------------------------------------
#  Programmer's calculator (pure logic, no Qt)
# ---------------------------------------------------------------------------
CALC_SIZES = (("BYTE", 8), ("WORD", 16), ("DWORD", 32), ("QWORD", 64))
CALC_PREC = {"|": 0, "^": 1, "&": 2, "<<": 3, ">>": 3, "+": 4, "-": 4, "*": 5, "/": 5, "%": 5}
CALC_SYMBOLS = {"+": "+", "-": "\u2212", "*": "\xd7", "/": "\xf7", "%": "mod",
                "<<": "<<", ">>": ">>", "&": "and", "|": "or", "^": "xor"}
CALC_DIGITS = {2: "01", 10: "0123456789", 16: "0123456789ABCDEF"}


def format_number(value: int, base: int, group: bool = True) -> str:
    if base == 16:
        s, g = "%X" % value, 4
    elif base == 2:
        s, g = bin(value)[2:], 4
    else:
        s, g = str(value), 3
    if group and len(s) > g:
        parts: list = []
        while s:
            parts.insert(0, s[-g:])
            s = s[:-g]
        s = " ".join(parts)
    return s


def parse_number(text: str):
    """'$D020', '0xd020', '#FF', 'FFh', '%1010', '0b1010', '1010b', '53280', '-1' -> int, or None."""
    t = text.strip().replace(" ", "").replace("_", "").replace("'", "")
    neg = t.startswith("-")
    if neg:
        t = t[1:]
    low = t.lower()
    base = 10
    for prefix, b in (("0x", 16), ("&h", 16), ("$", 16), ("#", 16), ("0b", 2), ("%", 2)):
        if low.startswith(prefix):
            low, base = low[len(prefix):], b
            break
    else:
        if low.endswith("h") and len(low) > 1:
            low, base = low[:-1], 16
        elif low.endswith("b") and len(low) > 1 and set(low[:-1]) <= set("01"):
            low, base = low[:-1], 2
    try:
        value = int(low, base)
    except ValueError:
        return None
    return -value if neg else value


def calc_evaluate(tokens, mask: int) -> int:
    """Evaluate [int | operator | '(' | ')'] with C-like precedence, unsigned modulo mask+1."""
    out: list = []
    ops: list = []

    def apply(op):
        b = out.pop()
        a = out.pop()
        if op in ("/", "%") and b == 0:
            raise ZeroDivisionError
        r = {"+": lambda: a + b, "-": lambda: a - b, "*": lambda: a * b, "/": lambda: a // b,
             "%": lambda: a % b, "<<": lambda: a << min(b, 128), ">>": lambda: a >> min(b, 128),
             "&": lambda: a & b, "|": lambda: a | b, "^": lambda: a ^ b}[op]()
        out.append(r & mask)

    for t in tokens:
        if isinstance(t, int):
            out.append(t & mask)
        elif t == "(":
            ops.append(t)
        elif t == ")":
            while ops and ops[-1] != "(":
                apply(ops.pop())
            if ops:
                ops.pop()
        else:
            while ops and ops[-1] != "(" and CALC_PREC[ops[-1]] >= CALC_PREC[t]:
                apply(ops.pop())
            ops.append(t)
    while ops:
        op = ops.pop()
        if op != "(":
            apply(op)
    return out[-1] & mask if out else 0


class CalcEngine:
    """State of the programmer's calculator. All values are unsigned, masked to the word size."""

    def __init__(self, base: int = 16, bits: int = 16):
        self.base = base
        self.bits = bits
        self.clear_all()

    @property
    def mask(self) -> int:
        return (1 << self.bits) - 1

    def clear_all(self):
        self.tokens: list = []       # finished part of the expression
        self.value = 0               # number on display
        self.ready = False           # value is an operand the next operator will take
        self.typing = False          # digits append to value
        self.done = False            # value is the result of '='
        self.history = ""            # the expression that produced the result
        self.error = ""

    def clear_entry(self):
        self.value = 0
        self.typing = False
        self.ready = False
        self.error = ""

    def _fresh(self):
        if self.error:
            self.clear_all()
        if self.done:
            self.tokens, self.done, self.history = [], False, ""

    def digit(self, d: str) -> bool:
        d = d.upper()
        if d not in CALC_DIGITS[self.base]:
            return False
        self._fresh()
        current = self.value if self.typing else 0
        new = current * self.base + int(d, 16)
        if new > self.mask:
            return False
        self.value, self.typing, self.ready = new, True, True
        return True

    def backspace(self):
        if self.typing:
            self.value //= self.base

    def set_value(self, v: int):
        """A complete number: paste, Not, negate."""
        if self.error:
            self.clear_all()
        if self.done:
            self.tokens, self.done = [], False
        self.value = v & self.mask
        self.ready, self.typing = True, False

    def unary(self, op: str):
        if self.error:
            return
        if op == "not":
            self.set_value(~self.value)
        elif op == "neg":
            self.set_value(-self.value)

    def operator(self, op: str):
        if self.error:
            return
        if self.done:
            self.tokens, self.done, self.history = [], False, ""
        if self.ready:
            self.tokens.append(self.value)
        elif self.tokens and self.tokens[-1] in CALC_PREC:
            self.tokens[-1] = op               # change your mind: replace the operator
            return
        elif not self.tokens or self.tokens[-1] == "(":
            self.tokens.append(self.value)
        self.tokens.append(op)
        self.ready = self.typing = False
        try:                                    # show the running result
            self.value = calc_evaluate(self._closed(self.tokens[:-1]), self.mask)
        except (ZeroDivisionError, IndexError):
            pass

    def open_paren(self):
        if self.error:
            return
        self._fresh()
        if self.ready and self.typing:
            return                              # "5(" is not allowed: type an operator first
        if self.tokens and not (self.tokens[-1] in CALC_PREC or self.tokens[-1] == "("):
            return
        self.tokens.append("(")
        self.ready = self.typing = False
        self.value = 0

    def close_paren(self):
        if self.error or self.tokens.count("(") <= self.tokens.count(")"):
            return
        if self.ready:
            self.tokens.append(self.value)
        elif self.tokens[-1] in CALC_PREC or self.tokens[-1] == "(":
            return
        self.tokens.append(")")
        self.ready = self.typing = False
        try:
            self.value = calc_evaluate(self._closed(self.tokens), self.mask)
        except (ZeroDivisionError, IndexError):
            pass

    @staticmethod
    def _closed(tokens):
        tokens = list(tokens)
        while tokens and (tokens[-1] in CALC_PREC or tokens[-1] == "("):
            tokens.pop()
        return tokens + [")"] * (tokens.count("(") - tokens.count(")"))

    def equals(self):
        if self.error:
            self.clear_all()
            return
        if self.done or not self.tokens:
            return
        toks = list(self.tokens)
        if self.ready or toks[-1] in CALC_PREC or toks[-1] == "(":
            toks.append(self.value)
        toks += [")"] * (toks.count("(") - toks.count(")"))
        text = self.render(toks) + " ="
        try:
            result = calc_evaluate(toks, self.mask)
        except ZeroDivisionError:
            self.clear_all()
            self.history = text
            self.error = "Cannot divide by zero"
            return
        self.tokens, self.value, self.history = [], result, text
        self.ready, self.typing, self.done = True, False, True

    def set_bits(self, bits: int):
        self.bits = bits
        self.value &= self.mask
        self.tokens = [t & self.mask if isinstance(t, int) else t for t in self.tokens]

    def signed(self) -> int:
        top = 1 << (self.bits - 1)
        return self.value - (1 << self.bits) if self.value & top else self.value

    def render(self, tokens=None) -> str:
        parts = []
        for t in (self.tokens if tokens is None else tokens):
            if isinstance(t, int):
                parts.append(format_number(t, self.base))
            else:
                parts.append(CALC_SYMBOLS.get(t, t))
        return " ".join(parts).replace("( ", "(").replace(" )", ")")

    def expression_text(self) -> str:
        return self.history if (self.done or self.error) else self.render()


# ============================================================================
#  GUI
# ============================================================================

from PySide6.QtCore import (QProcess, QProcessEnvironment, QRect, QSettings, QSize, Qt,  # noqa: E402
                            QTimer, Signal, qVersion)
from PySide6.QtGui import (QAction, QActionGroup, QColor, QFont, QFontDatabase, QGuiApplication, QIntValidator,  # noqa: E402
                           QFontMetricsF, QIcon, QKeySequence, QPainter, QPalette, QPixmap,
                           QShortcut, QSyntaxHighlighter, QTextCharFormat, QTextCursor,
                           QTextDocument, QTextFormat)
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QSizePolicy,  # noqa: E402
                               QMenu, QSplitter, QStackedWidget, QTabBar,
                               QDialogButtonBox, QDockWidget, QFileDialog, QFrame, QGridLayout,
                               QGroupBox, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
                               QMainWindow, QMessageBox, QPlainTextEdit, QPushButton, QStyle,
                               QTabWidget, QTextEdit, QToolButton, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

THEME = {
    "window": "#1b1c1f", "bg": "#1e1f22", "bg_alt": "#26282c", "output_bg": "#18191b",
    "fg": "#d4d7dd", "fg_dim": "#6c7380", "border": "#111214",
    "current_line": "#25272b", "selection": "#34496b", "occurrence": "#343c48",
    "bracket_bg": "#ffb02e", "bracket_fg": "#111111", "bracket_line": "#3a4a66",
    "bracket_bad": "#ff4d5a", "bracket_bad_fg": "#ffffff",
    "search_line": "#3b4354", "search_bg": "#f0c674", "search_fg": "#1e1f22",
    "gutter_bg": "#1b1c1f", "gutter_fg": "#4b5263", "gutter_cur": "#c8ccd4",
    "error_line": "#3d2225", "warning_line": "#3a3322",
    "error_fg": "#ff6b6b", "warning_fg": "#e5c07b", "ok_fg": "#7fd17f", "cmd_fg": "#61afef",
    "accent": "#4c8dd6",
}

SYNTAX_STYLE = {               # colour, bold, italic
    "mnemonic": ("#61afef", False, False),
    "directive": ("#c678dd", False, False),
    "preproc": ("#56b6c2", True, False),
    "label": ("#e5c07b", True, False),
    "number": ("#d19a66", False, False),
    "string": ("#98c379", False, False),
    "comment": ("#a6e3a1", False, True),       # soft pastel green
    "register": ("#e06c75", False, False),
    "call": ("#56b6c2", False, False),
    "keyword": ("#c678dd", False, False),
    "type": ("#e5c07b", False, False),
    "function": ("#61afef", False, False),
    "constant": ("#e06c75", False, False),
}

KIND_INFO = {                  # icon letter, colour, description
    "label": ("L", "#e5c07b", "Label"),
    "local": ("l", "#a8945e", "Local label"),
    "const": ("C", "#d19a66", "Constant / #define"),
    "macro": ("M", "#c678dd", "Macro"),
    "function": ("F", "#56b6c2", "Function"),
    "namespace": ("N", "#61afef", "Namespace / module"),
    "struct": ("S", "#98c379", "Struct / class / enum"),
}

FILE_FILTER = ("Source files (*.asm *.s *.a *.inc *.i *.z80 *.a80 *.asm65 *.lib *.ino *.cpp *.c *.h *.hpp);;"
               "Assembly (*.asm *.s *.a *.inc *.i *.z80 *.a80 *.asm65 *.lib);;"
               "Arduino / C / C++ (*.ino *.cpp *.cc *.c *.h *.hpp);;All files (*)")
_FAMILIES: Optional[set] = None


def monospace_font(size: int) -> QFont:
    global _FAMILIES
    if _FAMILIES is None:
        _FAMILIES = set(QFontDatabase.families())
    font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
    for fam in ("JetBrains Mono", "Fira Code", "Cascadia Code", "Source Code Pro", "Hack",
                "DejaVu Sans Mono", "Ubuntu Mono", "Liberation Mono"):
        if fam in _FAMILIES:
            font = QFont(fam)
            break
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setFixedPitch(True)
    font.setPointSize(size)
    return font


def dark_titlebar(widget):
    """Ask the window manager for the dark variant of the title bar.

    The title bar is drawn by the window manager, not by Qt. Cinnamon (Muffin),
    GNOME (Mutter) and some others honour the _GTK_THEME_VARIANT=dark hint that
    GTK dark-theme apps use. X11 only; silently does nothing elsewhere."""
    if QGuiApplication.platformName() != "xcb" or not shutil.which("xprop"):
        return
    try:
        wid = int(widget.winId())             # creates the native window if needed
        subprocess.run(["xprop", "-id", str(wid), "-f", "_GTK_THEME_VARIANT", "8u",
                        "-set", "_GTK_THEME_VARIANT", "dark"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass


def make_icon(color: str, letter: str) -> QIcon:
    pm = QPixmap(16, 16)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(color))
    p.drawRoundedRect(1, 1, 14, 14, 4, 4)
    f = QFont()
    f.setPixelSize(10)
    f.setBold(True)
    p.setFont(f)
    p.setPen(QColor(THEME["bg"]))
    p.drawText(QRect(0, 0, 16, 16), Qt.AlignmentFlag.AlignCenter, letter)
    p.end()
    return QIcon(pm)


# -- Syntax highlighter ------------------------------------------------------
class AsmHighlighter(QSyntaxHighlighter):
    def __init__(self, document, syntax=KICK):
        super().__init__(document)
        self.syntax = syntax
        self.formats = {}
        for kind, (color, bold, italic) in SYNTAX_STYLE.items():
            fmt = QTextCharFormat()
            fmt.setForeground(QColor(color))
            if bold:
                fmt.setFontWeight(QFont.Weight.Bold)
            if italic:
                fmt.setFontItalic(True)
            self.formats[kind] = fmt

    def set_syntax(self, syntax):
        if syntax != self.syntax:
            self.syntax = syntax
            self.rehighlight()

    def highlightBlock(self, text):
        tokens, state = tokenize(text, self.previousBlockState(), self.syntax)
        for start, length, kind in tokens:
            fmt = self.formats.get(kind)
            if fmt is not None:
                self.setFormat(start, length, fmt)
        self.setCurrentBlockState(state)


# -- Code editor -------------------------------------------------------------
class LineNumberArea(QWidget):
    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor

    def sizeHint(self):
        return QSize(self.editor.gutter_width(), 0)

    def paintEvent(self, event):
        self.editor.paint_gutter(event)


class CodeEditor(QPlainTextEdit):
    goto_requested = Signal(str, int)      # word, line
    files_dropped = Signal(list)
    zoom_requested = Signal(int)

    def __init__(self, path=None, parent=None):
        super().__init__(parent)
        self.path: Optional[str] = path
        self.untitled_name = "untitled.asm"
        self.encoding = "utf-8"
        self.newline = "\n"
        self.mtime: Optional[float] = None
        self.syntax_mode = "auto"
        self.syntax = KICK
        self.labels: list = []
        self.error_lines: dict = {}
        self._masked = ("", -1, "")         # (syntax, document revision, masked text)
        self.search_hit = False             # a find result is shown: bright selection + line
        self._searching = False
        self.highlighter = AsmHighlighter(self.document(), KICK)
        self.gutter = LineNumberArea(self)

        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setCursorWidth(2)
        self.blockCountChanged.connect(self._update_gutter_width)
        self.updateRequest.connect(self._update_gutter)
        self.cursorPositionChanged.connect(self._on_cursor)
        self._update_gutter_width()
        self._update_extra_selections()

    # names / fonts
    def display_name(self):
        return os.path.basename(self.path) if self.path else self.untitled_name

    def set_editor_font(self, font):
        self.setFont(font)
        self.gutter.setFont(font)
        self.setTabStopDistance(QFontMetricsF(font).horizontalAdvance(" ") * TAB_WIDTH)
        self._update_gutter_width()

    # gutter
    def gutter_width(self):
        digits = max(3, len(str(self.blockCount())))
        return 18 + self.fontMetrics().horizontalAdvance("9") * digits

    def _update_gutter_width(self, _=0):
        self.setViewportMargins(self.gutter_width(), 0, 0, 0)

    def _update_gutter(self, rect, dy):
        if dy:
            self.gutter.scroll(0, dy)
        else:
            self.gutter.update(0, rect.y(), self.gutter.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self._update_gutter_width()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        cr = self.contentsRect()
        self.gutter.setGeometry(QRect(cr.left(), cr.top(), self.gutter_width(), cr.height()))

    def paint_gutter(self, event):
        painter = QPainter(self.gutter)
        painter.fillRect(event.rect(), QColor(THEME["gutter_bg"]))
        block = self.firstVisibleBlock()
        number = block.blockNumber()
        top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        bottom = top + round(self.blockBoundingRect(block).height())
        current = self.textCursor().blockNumber()
        height = self.fontMetrics().height()
        width = self.gutter.width()
        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                kind = self.error_lines.get(number)
                if kind:
                    mark = THEME["error_fg"] if kind == "error" else THEME["warning_fg"]
                    painter.fillRect(0, top, 3, bottom - top, QColor(mark))
                    painter.setPen(QColor(mark))
                elif number == current:
                    painter.setPen(QColor(THEME["gutter_cur"]))
                else:
                    painter.setPen(QColor(THEME["gutter_fg"]))
                painter.drawText(0, top, width - 10, height, Qt.AlignmentFlag.AlignRight, str(number + 1))
            block = block.next()
            top = bottom
            bottom = top + round(self.blockBoundingRect(block).height())
            number += 1
        painter.end()

    # highlights
    def set_error_lines(self, lines):
        self.error_lines = dict(lines)
        self._update_extra_selections()
        self.gutter.update()

    def _on_cursor(self):
        if self.search_hit and not self._searching:
            self.set_search_hit(False)      # user moved on: back to normal colours
        self._update_extra_selections()
        self.gutter.update()

    def set_search_hit(self, on):
        self.search_hit = on
        pal = self.palette()
        R = QPalette.ColorRole
        pal.setColor(R.Highlight, QColor(THEME["search_bg"] if on else THEME["selection"]))
        pal.setColor(R.HighlightedText, QColor(THEME["search_fg"] if on else "#ffffff"))
        self.setPalette(pal)
        self._update_extra_selections()

    def show_search_result(self, find):
        """Run find(); scroll only if the result is off-screen, and then centre it."""
        self._searching = True
        scroll = self.verticalScrollBar().value()
        before = QTextCursor(self.textCursor())
        try:
            found = find()
            if not found:                                      # nothing found: stay where we were
                self.setTextCursor(before)
                self.verticalScrollBar().setValue(scroll)
        finally:
            self._searching = False
        if found:
            self.verticalScrollBar().setValue(scroll)          # undo Qt's minimal scroll ...
            if not self.viewport().rect().contains(self.cursorRect()):
                self.centerCursor()                            # ... and centre instead
            self.ensureCursorVisible()                         # horizontal, if needed
        self.set_search_hit(found)
        return found

    def _selection(self, cursor, color, full_width=False):
        sel = QTextEdit.ExtraSelection()
        sel.format.setBackground(QColor(color))
        if full_width:
            sel.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
        sel.cursor = cursor
        return sel

    def _update_extra_selections(self):
        sels = []
        cur = QTextCursor(self.textCursor())
        cur.clearSelection()
        sels.append(self._selection(cur, THEME["search_line" if self.search_hit else "current_line"], True))
        doc = self.document()
        for ln, kind in self.error_lines.items():
            block = doc.findBlockByNumber(ln)
            if block.isValid():
                color = THEME["error_line"] if kind == "error" else THEME["warning_line"]
                sels.append(self._selection(QTextCursor(block), color, True))
        if not self.textCursor().hasSelection():
            word = self.word_at_cursor()
            if len(word) >= 2 and word.lower() not in ALL_MNEMONICS and not word.startswith("."):
                flags = QTextDocument.FindFlag.FindCaseSensitively | QTextDocument.FindFlag.FindWholeWords
                c = doc.find(word, 0, flags)
                count = 0
                while not c.isNull() and count < 500:
                    sels.append(self._selection(c, THEME["occurrence"]))
                    c = doc.find(word, c, flags)
                    count += 1
                if count == 1:
                    sels.pop()
        sels += self._bracket_selections()
        self.setExtraSelections(sels)

    def masked_text(self):
        rev = self.document().revision()
        if self._masked[0] != self.syntax or self._masked[1] != rev:
            self._masked = (self.syntax, rev, mask_code(self.toPlainText(), self.syntax))
        return self._masked[2]

    def bracket_match(self):
        if self.textCursor().hasSelection():
            return None
        return find_bracket_match(self.masked_text(), self.textCursor().position())

    def _bracket_selections(self):
        found = self.bracket_match()
        if not found:
            return []
        here, partner = found
        doc = self.document()
        out = []
        if partner is not None:                         # the whole line of the partner bracket
            line = QTextEdit.ExtraSelection()
            line.format.setBackground(QColor(THEME["bracket_line"]))
            line.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
            line.cursor = QTextCursor(doc.findBlock(partner))
            out.append(line)
        for p in (here, partner):
            if p is None:
                continue
            c = QTextCursor(doc)
            c.setPosition(p)
            c.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
            sel = QTextEdit.ExtraSelection()
            bad = partner is None                       # no partner: bright red
            sel.format.setBackground(QColor(THEME["bracket_bad" if bad else "bracket_bg"]))
            sel.format.setForeground(QColor(THEME["bracket_bad_fg" if bad else "bracket_fg"]))
            sel.format.setFontWeight(QFont.Weight.Bold)
            sel.cursor = c
            out.append(sel)
        return out

    def goto_matching_bracket(self):
        found = self.bracket_match()
        if not found or found[1] is None:
            return
        a, b = found
        cur = self.textCursor()
        # land on the same side of the partner as the cursor is of this bracket
        cur.setPosition(b + 1 if cur.position() == a + 1 else b)
        self.setTextCursor(cur)
        self.ensureCursorVisible()

    # navigation helpers
    def word_at_cursor(self, cursor=None):
        cur = cursor if cursor is not None else self.textCursor()
        word, _, _ = word_at(cur.block().text(), cur.positionInBlock())
        return word

    def goto_line(self, line, col=0):
        line = max(0, min(line, self.blockCount() - 1))
        block = self.document().findBlockByNumber(line)
        cur = QTextCursor(block)
        cur.setPosition(block.position() + max(0, min(col, block.length() - 1)))
        self.setTextCursor(cur)
        self.centerCursor()
        self.setFocus()

    # editing
    def _selected_blocks(self):
        cur = self.textCursor()
        doc = self.document()
        start = doc.findBlock(cur.selectionStart()).blockNumber()
        end_block = doc.findBlock(cur.selectionEnd())
        end = end_block.blockNumber()
        if cur.hasSelection() and cur.selectionEnd() == end_block.position() and end > start:
            end -= 1
        return start, end

    def _transform_lines(self, func):
        a, b = self._selected_blocks()
        doc = self.document()
        edit = QTextCursor(doc)
        edit.beginEditBlock()
        for n in range(a, b + 1):
            block = doc.findBlockByNumber(n)
            text = block.text()
            new = func(text)
            if new is not None and new != text:
                c = QTextCursor(block)
                c.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
                c.insertText(new)
        edit.endEditBlock()
        start = doc.findBlockByNumber(a)
        end = doc.findBlockByNumber(b)
        sel = QTextCursor(start)
        sel.setPosition(end.position() + end.length() - 1, QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(sel)

    def set_text_keep_undo(self, text):
        """Replace the whole text as one undoable step, keeping cursor and scroll position."""
        pos = self.textCursor().position()
        scroll = self.verticalScrollBar().value()
        cur = QTextCursor(self.document())
        cur.select(QTextCursor.SelectionType.Document)
        cur.insertText(text)
        cur = self.textCursor()
        cur.setPosition(min(pos, max(0, self.document().characterCount() - 1)))
        self.setTextCursor(cur)
        self.verticalScrollBar().setValue(scroll)

    def untabify(self):
        """Convert any tab characters to spaces. Returns True if something changed."""
        text = self.toPlainText()
        if "\t" not in text:
            return False
        self.set_text_keep_undo(text.expandtabs(TAB_WIDTH))
        return True

    def indent_lines(self):
        self._transform_lines(lambda t: INDENT + t if t.strip() else None)

    def unindent_lines(self):
        def f(t):
            n = len(t) - len(t.lstrip(" "))
            return t[min(n, TAB_WIDTH):] if n else None
        self._transform_lines(f)

    def toggle_comment(self):
        prefix = ";" if self.syntax == SJASM else "//"
        a, b = self._selected_blocks()
        doc = self.document()
        lines = [doc.findBlockByNumber(n).text() for n in range(a, b + 1)]
        nonblank = [t for t in lines if t.strip()]
        uncomment = bool(nonblank) and all(t.lstrip().startswith(prefix) for t in nonblank)

        def f(t):
            if not t.strip():
                return None
            if uncomment:
                i = t.find(prefix)
                rest = t[i + len(prefix):]
                if rest.startswith(" "):
                    rest = rest[1:]
                return t[:i] + rest
            return prefix + " " + t
        self._transform_lines(f)

    def keyPressEvent(self, e):
        key, mods = e.key(), e.modifiers()
        ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        cur = self.textCursor()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not ctrl:
            line = cur.block().text()
            before = line[:cur.positionInBlock()]
            indent = re.match(r"[ \t]*", line).group(0)[:len(before)]
            if self.syntax == CPP:
                if before.rstrip().endswith("{"):
                    indent += INDENT
            # a bare label in column 0 -> indent the next line
            elif not indent and re.fullmatch(r"[A-Za-z_.@!][\w.?!@#]*:?\s*", before):
                bare = before.strip().rstrip(":").lower().lstrip(".")
                if bare not in SJ_DIRSET or before.strip().endswith(":"):
                    indent = INDENT
            self.insertPlainText("\n" + indent)
            self.ensureCursorVisible()
            return
        if e.text() == "}" and self.syntax == CPP and not cur.hasSelection():
            before = cur.block().text()[:cur.positionInBlock()]
            if before and not before.strip(" "):        # '}' on an empty line: dedent one level
                n = (len(before) - 1) % TAB_WIDTH + 1
                cur.movePosition(QTextCursor.MoveOperation.Left, QTextCursor.MoveMode.KeepAnchor, n)
                cur.insertText("}")
                self.setTextCursor(cur)
                return
        if key == Qt.Key.Key_Tab and not ctrl:
            a, b = self._selected_blocks()
            if cur.hasSelection() and b > a:
                self.indent_lines()
            else:                               # spaces up to the next 4-column stop
                col = cur.selectionStart() - cur.block().position()
                self.insertPlainText(" " * (TAB_WIDTH - col % TAB_WIDTH))
            return
        if key == Qt.Key.Key_Backspace and not cur.hasSelection() and not ctrl:
            before = cur.block().text()[:cur.positionInBlock()]
            if before and not before.strip(" "):    # only spaces before the cursor
                n = (len(before) - 1) % TAB_WIDTH + 1   # back to the previous 4-column stop
                cur.movePosition(QTextCursor.MoveOperation.Left, QTextCursor.MoveMode.KeepAnchor, n)
                cur.removeSelectedText()
                self.setTextCursor(cur)
                return
        if key == Qt.Key.Key_Backtab:
            self.unindent_lines()
            return
        if key == Qt.Key.Key_Home and not ctrl:
            text = cur.block().text()
            first = len(text) - len(text.lstrip())
            target = first if cur.positionInBlock() != first else 0
            mode = QTextCursor.MoveMode.KeepAnchor if shift else QTextCursor.MoveMode.MoveAnchor
            cur.setPosition(cur.block().position() + target, mode)
            self.setTextCursor(cur)
            return
        super().keyPressEvent(e)

    def mouseReleaseEvent(self, e):
        super().mouseReleaseEvent(e)
        if e.button() == Qt.MouseButton.LeftButton and e.modifiers() & Qt.KeyboardModifier.ControlModifier:
            cur = self.cursorForPosition(e.position().toPoint())
            word = self.word_at_cursor(cur)
            if word:
                self.goto_requested.emit(word, cur.blockNumber())

    def request_goto_at_cursor(self):
        word = self.word_at_cursor()
        if word:
            self.goto_requested.emit(word, self.textCursor().blockNumber())

    def wheelEvent(self, e):
        if e.modifiers() & Qt.KeyboardModifier.ControlModifier:
            dy = e.angleDelta().y()
            if dy:
                self.zoom_requested.emit(1 if dy > 0 else -1)
            return
        super().wheelEvent(e)

    def canInsertFromMimeData(self, source):
        return source.hasUrls() or super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source):
        if source.hasUrls():
            files = [u.toLocalFile() for u in source.urls() if u.isLocalFile()]
            if files:
                self.files_dropped.emit(files)
                return
        if source.hasText() and "\t" in source.text():
            self.insertPlainText(source.text().expandtabs(TAB_WIDTH))
            return
        super().insertFromMimeData(source)


# -- Output panel ------------------------------------------------------------
class EditorTabs(QWidget):
    """One tab bar over one or two editor panes side by side.

    Click a tab: show it in the active pane.  Shift+click: show it in the other pane
    (opening the split if needed).  The active pane is the one last clicked or typed in;
    currentWidget() is its editor, so all commands work on the active pane."""
    currentChanged = Signal(int)
    tabCloseRequested = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.bar = QTabBar()
        self.bar.setDocumentMode(True)
        self.bar.setTabsClosable(True)
        self.bar.setMovable(True)
        self.bar.setExpanding(False)
        self.bar.setUsesScrollButtons(True)
        self.bar.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.bar.setDrawBase(False)            # Qt's base line under the tabs shows up light
        self._fix_bar_height()
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(3)
        self.frames = []
        self.stacks = []
        for _ in range(2):
            frame = QFrame()
            frame.setObjectName("pane")
            fl = QVBoxLayout(frame)
            fl.setContentsMargins(0, 0, 0, 0)
            stack = QStackedWidget()
            fl.addWidget(stack)
            self.splitter.addWidget(frame)
            self.frames.append(frame)
            self.stacks.append(stack)
        self.frames[1].hide()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(self.bar)
        lay.addWidget(self.splitter, 1)
        # solid dark background everywhere, so no gap between widgets can show a light colour
        for w in [self, self.splitter] + self.frames + self.stacks:
            w.setAutoFillBackground(True)
            pal = w.palette()
            pal.setColor(QPalette.ColorRole.Window, QColor(THEME["bg"]))
            w.setPalette(pal)

        self.editors: list = []            # in tab order
        self.shown: list = [None, None]    # editor visible in the left / right pane
        self.active = 0
        self._busy = False                 # ignore tab bar signals while we change things
        self.bar.tabBarClicked.connect(self._on_clicked)
        self.bar.currentChanged.connect(self._on_bar_current)
        self.bar.tabCloseRequested.connect(lambda i: self.tabCloseRequested.emit(i))
        self.bar.tabMoved.connect(self._on_moved)
        self.bar.customContextMenuRequested.connect(self._context_menu)
        QApplication.instance().focusChanged.connect(self._on_focus)
        self._update_look()

    def _fix_bar_height(self):
        """A stand-alone QTabBar that gets its tabs before the window is shown can keep
        the zero height it had while empty. A fixed minimum height prevents that."""
        self.bar.setMinimumHeight(self.bar.fontMetrics().height() + 18)
        self.bar.updateGeometry()

    def showEvent(self, e):
        super().showEvent(e)
        self._fix_bar_height()

    # --- QTabWidget-like API used by the main window
    @property
    def split(self):
        return self.shown[1] is not None

    def count(self):
        return len(self.editors)

    def widget(self, i):
        return self.editors[i] if 0 <= i < len(self.editors) else None

    def indexOf(self, ed):
        for i, e in enumerate(self.editors):
            if e is ed:
                return i
        return -1

    def currentWidget(self):
        return self.shown[self.active]

    def currentIndex(self):
        return self.indexOf(self.currentWidget())

    def setTabText(self, i, text):
        self.bar.setTabText(i, text)

    def setTabToolTip(self, i, text):
        self.bar.setTabToolTip(i, text)

    def addTab(self, ed, title):
        self._busy = True
        try:
            self.editors.append(ed)
            self.stacks[0].addWidget(ed)
            idx = self.bar.addTab(title)
        finally:
            self._busy = False
        self.bar.updateGeometry()
        self._update_marks()
        return idx

    def setCurrentIndex(self, i):
        if not 0 <= i < len(self.editors):
            return
        ed = self.editors[i]
        pane = self._pane_of(ed)
        if pane is None:
            pane = self.active
            self._place(ed, pane)
        self._activate(pane)

    def setCurrentWidget(self, ed):
        self.setCurrentIndex(self.indexOf(ed))

    def removeTab(self, i):
        if not 0 <= i < len(self.editors):
            return
        ed = self.editors[i]
        pane = self._pane_of(ed)
        was_split = self.split
        self._busy = True
        try:
            self.editors.pop(i)
            self.bar.removeTab(i)
            for st in self.stacks:
                if st.indexOf(ed) >= 0:
                    st.removeWidget(ed)
        finally:
            self._busy = False
        if pane is None:                       # a tab that was not on screen
            self._sync_bar()
            return
        self.shown[pane] = None
        other = 1 - pane
        # fill the pane with a neighbouring tab that is not already in the other pane
        for cand in self.editors[i:] + self.editors[:i][::-1]:
            if cand is not self.shown[other]:
                self._place(cand, pane)
                self._activate(self.active)
                return
        if was_split:                          # nothing left for this pane: close the split
            survivor = self.shown[other]
            self.shown = [None, None]
            self._unsplit_widgets()
            if survivor is not None:
                self._place(survivor, 0)
            self._activate(0)
            return
        self.active = 0
        self._sync_bar()
        self.currentChanged.emit(-1)

    # --- split handling
    def show_in_other_pane(self, i):
        if not 0 <= i < len(self.editors):
            return
        ed = self.editors[i]
        pane = self._pane_of(ed)
        if not self.split:
            if pane == 0 or len(self.editors) < 2:
                return                         # it is already the one on screen
            self.frames[1].show()
            self._place(ed, 1)
            w = max(self.splitter.width(), 2)
            self.splitter.setSizes([w // 2, w - w // 2])
            self._activate(1)
        elif pane is not None:
            self._activate(pane)
        else:
            target = 1 - self.active
            self._place(ed, target)
            self._activate(target)

    def close_split(self):
        if not self.split:
            return
        keep = self.shown[self.active]
        self.shown = [None, None]
        self._unsplit_widgets()
        self._place(keep, 0)
        self._activate(0)

    def focus_pane(self, pane):
        if pane == 1 and not self.split:
            return
        if self.shown[pane] is not None:
            self._activate(pane)

    # --- internals
    def _pane_of(self, ed):
        for p in (0, 1):
            if ed is not None and self.shown[p] is ed:
                return p
        return None

    def _unsplit_widgets(self):
        st0, st1 = self.stacks
        for w in [st1.widget(k) for k in range(st1.count())]:
            st1.removeWidget(w)
            st0.addWidget(w)
        self.frames[1].hide()

    def _place(self, ed, pane):
        other = self.stacks[1 - pane]
        if other.indexOf(ed) >= 0:
            other.removeWidget(ed)
        stack = self.stacks[pane]
        if stack.indexOf(ed) < 0:
            stack.addWidget(ed)
        stack.setCurrentWidget(ed)
        self.shown[pane] = ed

    def _activate(self, pane, focus=True):
        self.active = pane
        ed = self.shown[pane]
        self._sync_bar()
        self._update_look()
        if focus and ed is not None:
            ed.setFocus()
        self.currentChanged.emit(self.indexOf(ed))

    def _sync_bar(self):
        i = self.indexOf(self.shown[self.active])
        if i >= 0 and self.bar.currentIndex() != i:
            self._busy = True
            try:
                self.bar.setCurrentIndex(i)
            finally:
                self._busy = False
        self._update_marks()

    def _update_marks(self):
        other = self.shown[1 - self.active] if self.split else None
        for k, e in enumerate(self.editors):
            self.bar.setTabTextColor(k, QColor(THEME["accent"]) if e is other else QColor(THEME["fg"]))

    def _update_look(self):
        for p, frame in enumerate(self.frames):
            on = self.split and p == self.active
            color = THEME["accent"] if on else THEME["bg"]
            frame.setStyleSheet(f"QFrame#pane {{ border: none; border-top: 2px solid {color}; "
                                f"background: {THEME['bg']}; }}")

    def _on_clicked(self, i):
        if i >= 0 and QApplication.keyboardModifiers() & Qt.KeyboardModifier.ShiftModifier:
            self.show_in_other_pane(i)

    def _on_bar_current(self, i):
        if not self._busy and i >= 0:
            self.setCurrentIndex(i)

    def _on_moved(self, a, b):
        self.editors.insert(b, self.editors.pop(a))
        self._update_marks()

    def _on_focus(self, _old, new):
        w = new
        while w is not None and not isinstance(w, CodeEditor):
            w = w.parentWidget()
        if w is None:
            return
        pane = self._pane_of(w)
        if pane is not None and pane != self.active:
            self._activate(pane, focus=False)

    def _context_menu(self, pos):
        i = self.bar.tabAt(pos)
        menu = QMenu(self)
        other = menu.addAction("Show in Other Pane  (Shift+click)")
        other.setEnabled(i >= 0 and len(self.editors) > 1)
        other.triggered.connect(lambda _c=False: self.show_in_other_pane(i))
        unsplit = menu.addAction("Close Split")
        unsplit.setEnabled(self.split)
        unsplit.triggered.connect(lambda _c=False: self.close_split())
        menu.addSeparator()
        close = menu.addAction("Close Tab")
        close.setEnabled(i >= 0)
        close.triggered.connect(lambda _c=False: self.tabCloseRequested.emit(i))
        menu.exec(self.bar.mapToGlobal(pos))


class OutputView(QPlainTextEdit):
    location_clicked = Signal(str, int, int)

    COLORS = {"normal": THEME["fg"], "error": THEME["error_fg"], "warning": THEME["warning_fg"],
              "ok": THEME["ok_fg"], "cmd": THEME["cmd_fg"], "info": THEME["fg_dim"]}

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("output")
        self.setReadOnly(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setMaximumBlockCount(50000)
        self.setUndoRedoEnabled(False)
        self.viewport().setMouseTracking(True)
        self.cwd = os.getcwd()
        self.locations: list = []
        self._partial = ""
        self._last_flag: Optional[str] = None
        self._loc_cache: dict = {}
        self._ansi = ANSI_RESET

    def begin(self, cwd):
        self.clear()
        self.cwd = cwd
        self.locations = []
        self._partial = ""
        self._last_flag = None
        self._loc_cache = {}
        self._ansi = ANSI_RESET

    def _location(self, text):
        if text not in self._loc_cache:
            if len(self._loc_cache) > 5000:
                self._loc_cache.clear()
            self._loc_cache[text] = parse_location(text, self.cwd)
        return self._loc_cache[text]

    def write_line(self, text, kind=None):
        text = text.rstrip("\r")
        parts = text.split("\r")             # progress output: keep what's visible last,
        for hidden in parts[:-1]:             # but keep the colour state from the rest
            _segs, self._ansi = parse_ansi(hidden, self._ansi)
        segments, self._ansi = parse_ansi(parts[-1], self._ansi)
        text = "".join(t for t, _st in segments)
        loc = None
        if kind is None:
            kind = classify_output_line(text)
            loc = self._location(text)
        # if the script colours this line itself, its colours win over our error/warning colours
        own_colours = any(st[0] for _t, st in segments)
        base = THEME["fg"] if own_colours else self.COLORS.get(kind, THEME["fg"])
        if loc:
            flag = kind if kind in ("error", "warning") else (self._last_flag or "error")
            self.locations.append((loc[0], loc[1], loc[2], flag))
            self._last_flag = None
        elif kind in ("error", "warning"):
            self._last_flag = kind
        sb = self.verticalScrollBar()
        at_bottom = sb.value() >= sb.maximum() - 4
        cur = QTextCursor(self.document())
        cur.movePosition(QTextCursor.MoveOperation.End)
        for seg, (fg, bg, bold, dim, italic, under) in segments or [("", ANSI_RESET)]:
            fmt = QTextCharFormat()
            color = QColor(fg or base)
            fmt.setForeground(color.darker(150) if dim else color)
            if bg:
                fmt.setBackground(QColor(bg))
            if bold:
                fmt.setFontWeight(QFont.Weight.Bold)
            if italic:
                fmt.setFontItalic(True)
            if under or loc:
                fmt.setFontUnderline(True)
            cur.insertText(seg, fmt)
        cur.insertText("\n", QTextCharFormat())
        if at_bottom:
            sb.setValue(sb.maximum())

    def feed(self, data):
        if not data:
            return
        lines = (self._partial + data).split("\n")
        self._partial = lines.pop()
        for line in lines:
            self.write_line(line)

    def flush(self):
        if self._partial:
            self.write_line(self._partial)
            self._partial = ""

    def _loc_at(self, pos):
        return self._location(self.cursorForPosition(pos).block().text())

    def mouseMoveEvent(self, e):
        super().mouseMoveEvent(e)
        shape = Qt.CursorShape.PointingHandCursor if self._loc_at(e.position().toPoint()) \
            else Qt.CursorShape.IBeamCursor
        self.viewport().setCursor(shape)

    def mouseReleaseEvent(self, e):
        super().mouseReleaseEvent(e)
        if e.button() == Qt.MouseButton.LeftButton and not self.textCursor().hasSelection():
            loc = self._loc_at(e.position().toPoint())
            if loc:
                self.location_clicked.emit(*loc)


# -- Label panel -------------------------------------------------------------
class LabelPanel(QWidget):
    label_activated = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(6)
        top = QHBoxLayout()
        top.setSpacing(4)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Filter labels\u2026")
        self.filter.setClearButtonEnabled(True)
        self.sort_btn = QToolButton()
        self.sort_btn.setText("A\u2013Z")
        self.sort_btn.setCheckable(True)
        self.sort_btn.setToolTip("Sort alphabetically (otherwise in file order)")
        top.addWidget(self.filter)
        top.addWidget(self.sort_btn)
        lay.addLayout(top)
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setIndentation(14)
        self.tree.setUniformRowHeights(True)
        self.tree.setFrameShape(QFrame.Shape.NoFrame)
        lay.addWidget(self.tree)

        self.icons = {k: make_icon(c, letter) for k, (letter, c, _) in KIND_INFO.items()}
        self.labels: list = []
        self._signature = None
        self._expanded: set = set()
        self._index: list = []          # sorted [(line, seq, item)]
        self.filter.textChanged.connect(lambda _t: self.refresh_view())
        self.sort_btn.toggled.connect(lambda _c: self.refresh_view())
        self.tree.itemClicked.connect(lambda item, _c: self._activate(item))
        self.tree.itemActivated.connect(lambda item, _c: self._activate(item))
        self.tree.itemExpanded.connect(lambda item: self._expanded.add(item.text(0)))
        self.tree.itemCollapsed.connect(lambda item: self._expanded.discard(item.text(0)))

    def _activate(self, item):
        line = item.data(0, Qt.ItemDataRole.UserRole)
        if line is not None:
            self.label_activated.emit(int(line))

    def set_labels(self, labels):
        sig = [(lab.name, lab.line, lab.kind, lab.parent) for lab in labels]
        if sig == self._signature:
            return
        self._signature = sig
        self.labels = labels
        self.refresh_view()

    def _item(self, lab, text):
        if lab.kind == "function":
            text += "()"
        letter, _c, desc = KIND_INFO.get(lab.kind, KIND_INFO["label"])
        it = QTreeWidgetItem([text])
        it.setData(0, Qt.ItemDataRole.UserRole, lab.line)
        it.setIcon(0, self.icons.get(lab.kind, self.icons["label"]))
        it.setToolTip(0, f"{desc} \u00b7 line {lab.line + 1}")
        return it

    def refresh_view(self):
        scroll = self.tree.verticalScrollBar().value()
        self.tree.clear()
        self._index = []
        flt = self.filter.text().strip().lower()
        sort = self.sort_btn.isChecked()

        def key(lab):
            return lab.name.lstrip("@.").lower()

        if flt:
            hits = [lab for lab in self.labels if flt in lab.full_name.lower()]
            if sort:
                hits.sort(key=key)
            for lab in hits:
                it = self._item(lab, lab.full_name)
                self.tree.addTopLevelItem(it)
                self._index.append((lab.line, len(self._index), it))
        else:
            groups: list = []
            by_name: dict = {}
            for lab in self.labels:
                if lab.parent is not None and lab.parent in by_name:
                    by_name[lab.parent][1].append(lab)
                else:
                    g = (lab, [])
                    groups.append(g)
                    if lab.kind in ("label", "struct"):
                        by_name[lab.name.lstrip("@")] = g
            if sort:
                groups.sort(key=lambda g: key(g[0]))
            for lab, children in groups:
                it = self._item(lab, lab.name)
                self.tree.addTopLevelItem(it)
                self._index.append((lab.line, len(self._index), it))
                if children:
                    if sort:
                        children.sort(key=key)
                    for ch in children:
                        ci = self._item(ch, ch.name)
                        it.addChild(ci)
                        self._index.append((ch.line, len(self._index), ci))
                    it.setExpanded(lab.name in self._expanded)
        self._index.sort(key=lambda t: (t[0], t[1]))
        self.tree.verticalScrollBar().setValue(scroll)

    def sync_to_line(self, line):
        if not self._index or self.filter.text().strip():
            return
        i = bisect.bisect_right([t[0] for t in self._index], line) - 1
        if i < 0:
            self.tree.clearSelection()
            return
        item = self._index[i][2]
        parent = item.parent()
        if parent is not None and not parent.isExpanded():
            item = parent
        if self.tree.currentItem() is not item:
            self.tree.setCurrentItem(item)
            self.tree.scrollToItem(item)


# -- Find / replace bar ------------------------------------------------------
class FindBar(QWidget):
    def __init__(self, win):
        super().__init__(win)
        self.win = win
        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 4, 8, 4)
        lay.setSpacing(4)
        self.find_edit = QLineEdit()
        self.find_edit.setPlaceholderText("Find")
        self.replace_edit = QLineEdit()
        self.replace_edit.setPlaceholderText("Replace")
        self.case_cb = QCheckBox("Match case")
        self.status = QLabel("")
        self.status.setStyleSheet(f"color: {THEME['fg_dim']};")
        buttons = []
        for text, slot in (("\u25c0", lambda: self.find(True)), ("\u25b6", lambda: self.find(False)),
                           ("Replace", self.replace_one), ("All", self.replace_all), ("\u2715", self.close_bar)):
            b = QToolButton()
            b.setText(text)
            b.clicked.connect(lambda _c=False, s=slot: s())
            buttons.append(b)
        lay.addWidget(self.find_edit, 3)
        lay.addWidget(buttons[0])
        lay.addWidget(buttons[1])
        lay.addWidget(self.case_cb)
        lay.addSpacing(10)
        lay.addWidget(self.replace_edit, 2)
        lay.addWidget(buttons[2])
        lay.addWidget(buttons[3])
        lay.addWidget(self.status, 1)
        lay.addWidget(buttons[4])
        self.find_edit.returnPressed.connect(lambda: self.find(False))
        self.replace_edit.returnPressed.connect(self.replace_one)
        self.find_edit.textEdited.connect(lambda _t: self.find(False, incremental=True))
        back = QShortcut(QKeySequence("Shift+Return"), self.find_edit)
        back.setContext(Qt.ShortcutContext.WidgetShortcut)
        back.activated.connect(lambda: self.find(True))
        esc = QShortcut(QKeySequence("Escape"), self)
        esc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        esc.activated.connect(self.close_bar)

    def open_bar(self, replace=False):
        ed = self.win.current_editor()
        if ed is not None:
            sel = ed.textCursor().selectedText()
            if sel and "\u2029" not in sel:
                self.find_edit.setText(sel)
        self.show()
        target = self.replace_edit if replace and self.find_edit.text() else self.find_edit
        target.setFocus()
        target.selectAll()

    def close_bar(self):
        self.hide()
        ed = self.win.current_editor()
        if ed is not None:
            ed.set_search_hit(False)
            ed.setFocus()

    def _flags(self, backward):
        flags = None
        if backward:
            flags = QTextDocument.FindFlag.FindBackward
        if self.case_cb.isChecked():
            cs = QTextDocument.FindFlag.FindCaseSensitively
            flags = cs if flags is None else flags | cs
        return flags

    def _do_find(self, ed, text, flags):
        return ed.find(text, flags) if flags is not None else ed.find(text)

    def find(self, backward=False, incremental=False):
        ed = self.win.current_editor()
        text = self.find_edit.text()
        if ed is None or not text:
            self.status.setText("")
            return False
        flags = self._flags(backward)

        def do_find():
            if incremental:
                cur = ed.textCursor()
                cur.setPosition(cur.selectionStart())
                ed.setTextCursor(cur)
            if self._do_find(ed, text, flags):
                return True
            cur = ed.textCursor()                  # wrap around
            cur.movePosition(QTextCursor.MoveOperation.End if backward else QTextCursor.MoveOperation.Start)
            ed.setTextCursor(cur)
            return self._do_find(ed, text, flags)
        found = ed.show_search_result(do_find)
        self.status.setText("" if found else "Not found")
        self.find_edit.setStyleSheet("" if found else f"QLineEdit {{ border-color: {THEME['error_fg']}; }}")
        return found

    def _matches(self, selected, text):
        if self.case_cb.isChecked():
            return selected == text
        return selected.lower() == text.lower()

    def replace_one(self):
        ed = self.win.current_editor()
        text = self.find_edit.text()
        if ed is None or not text:
            return
        cur = ed.textCursor()
        if cur.hasSelection() and self._matches(cur.selectedText(), text):
            cur.insertText(self.replace_edit.text())
        self.find(False)

    def replace_all(self):
        ed = self.win.current_editor()
        text = self.find_edit.text()
        if ed is None or not text:
            return
        doc = ed.document()
        flags = self._flags(False)
        count = 0
        edit = QTextCursor(doc)
        edit.beginEditBlock()
        c = doc.find(text, 0, flags) if flags is not None else doc.find(text, 0)
        while not c.isNull():
            c.insertText(self.replace_edit.text())
            count += 1
            c = doc.find(text, c, flags) if flags is not None else doc.find(text, c)
        edit.endEditBlock()
        self.status.setText(f"Replaced {count}")


# -- Build / Program script settings dialog -----------------------------------
class ScriptsDialog(QDialog):
    TITLES = {"build": "Build", "program": "Program"}

    def __init__(self, parent, src, entries, start_dir, store_path):
        super().__init__(parent)
        self.setWindowTitle(f"Scripts for {os.path.basename(src)}")
        self.setMinimumWidth(680)
        self.start_dir = start_dir
        lay = QVBoxLayout(self)
        head = QLabel(src)
        head.setTextFormat(Qt.TextFormat.PlainText)
        head.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        head.setStyleSheet(f"color: {THEME['fg_dim']};")
        lay.addWidget(head)
        self.rows = {}
        for action in ACTIONS:
            entry = entries.get(action) or {}
            box = QGroupBox(self.TITLES[action])
            grid = QGridLayout(box)
            path = QLineEdit(entry.get("script", ""))
            path.setPlaceholderText("Python script (or executable) - leave empty for none")
            browse = QPushButton("Browse\u2026")
            browse.clicked.connect(lambda _c=False, e=path: self._browse(e))
            clear = QPushButton("Clear")
            clear.clicked.connect(lambda _c=False, e=path: e.clear())
            args = QLineEdit(entry.get("args", "{file}"))
            args.setPlaceholderText("e.g.  {file}   or   --port /dev/ttyUSB0 {base}")
            cwd = QComboBox()
            cwd.addItems(["Folder of the source file", "Folder of the script"])
            cwd.setCurrentIndex(1 if entry.get("cwd") == "script" else 0)
            grid.addWidget(QLabel("Script"), 0, 0)
            grid.addWidget(path, 0, 1)
            grid.addWidget(browse, 0, 2)
            grid.addWidget(clear, 0, 3)
            grid.addWidget(QLabel("Arguments"), 1, 0)
            grid.addWidget(args, 1, 1, 1, 3)
            grid.addWidget(QLabel("Run in"), 2, 0)
            grid.addWidget(cwd, 2, 1, 1, 3)
            grid.setColumnStretch(1, 1)
            lay.addWidget(box)
            self.rows[action] = (path, args, cwd)
        help_text = QLabel(
            "Arguments may use {file} (full path of the source file), {dir} (its folder), "
            "{name} (file name) and {base} (name without extension).\n"
            "Scripts also get BANKSWITCH_FILE, BANKSWITCH_DIR, BANKSWITCH_NAME and BANKSWITCH_ACTION "
            "as environment variables.  .py files run with python3, anything else is "
            "executed directly.\n"
            f"Stored in {store_path}")
        help_text.setWordWrap(True)
        help_text.setStyleSheet(f"color: {THEME['fg_dim']};")
        lay.addWidget(help_text)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

    def focus_action(self, action):
        if action in self.rows:
            self.rows[action][0].setFocus()

    def _browse(self, edit):
        current = os.path.expanduser(edit.text().strip())
        start = current if current else self.start_dir
        path, _ = QFileDialog.getOpenFileName(self, "Choose script", start,
                                              "Python scripts (*.py);;All files (*)")
        if path:
            edit.setText(path)
            self.start_dir = os.path.dirname(path)

    def _accept(self):
        for action, (path, _a, _c) in self.rows.items():
            p = os.path.expanduser(path.text().strip())
            if p and not os.path.isfile(p):
                QMessageBox.warning(self, "Script not found",
                                    f"{self.TITLES[action]} script does not exist:\n{p}")
                path.setFocus()
                return
        self.accept()

    def result_entries(self):
        out = {}
        for action, (path, args, cwd) in self.rows.items():
            p = path.text().strip()
            out[action] = {"script": os.path.abspath(os.path.expanduser(p)),
                           "args": args.text().strip(),
                           "cwd": "script" if cwd.currentIndex() == 1 else "source"} if p else None
        return out


# -- Main window -------------------------------------------------------------
class BaseRow(QFrame):
    """One line of the calculator: 'HEX  D020'. Click = use this base, double-click = copy."""
    clicked = Signal()
    double_clicked = Signal()

    def __init__(self, name, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 3, 6, 3)
        self.name = QLabel(name)
        self.name.setFixedWidth(34)
        self.value = QLabel("0")
        self.value.setWordWrap(True)
        lay.addWidget(self.name, 0, Qt.AlignmentFlag.AlignTop)
        lay.addWidget(self.value, 1)
        self.setToolTip("Click: calculate in this base \xb7 double-click: copy")
        self.set_active(False)

    def set_active(self, on):
        bar = THEME["accent"] if on else "transparent"
        bg = "#24272c" if on else "transparent"
        fg = "#ffffff" if on else THEME["fg"]
        self.setStyleSheet(f"BaseRow {{ border-left: 3px solid {bar}; background: {bg}; border-radius: 3px; }}"
                           f"QLabel {{ color: {fg}; background: transparent; }}")
        f = self.name.font()
        f.setBold(on)
        self.name.setFont(f)

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()

    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self.double_clicked.emit()


class PortCombo(QComboBox):
    """Combo box that refreshes its list of ports just before it opens."""
    about_to_show = Signal()

    def showPopup(self):
        self.about_to_show.emit()
        super().showPopup()


class SerialPanel(QWidget):
    """Serial monitor: like the Arduino IDE's, in the bottom panel."""
    connected_changed = Signal(bool)

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.port = None                        # serial.Serial while connected
        self.stream = SerialStream()
        self._resume_dev = None
        self._resume_tries = 0
        self.timer = QTimer(self)
        self.timer.setInterval(20)
        self.timer.timeout.connect(self._poll)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 4, 6, 6)
        lay.setSpacing(4)

        top = QHBoxLayout()
        top.setSpacing(6)
        self.port_combo = PortCombo()
        self.port_combo.setMinimumContentsLength(30)
        self.port_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.port_combo.about_to_show.connect(self.refresh_ports)
        self.port_combo.activated.connect(lambda _i: self._port_chosen())
        refresh = QToolButton()
        refresh.setText("\u27f3")
        refresh.setToolTip("Look for serial ports again")
        refresh.clicked.connect(lambda _c=False: self.refresh_ports())
        self.baud_combo = QComboBox()
        self.baud_combo.setEditable(True)
        self.baud_combo.addItems([str(b) for b in BAUD_RATES])
        self.baud_combo.setValidator(QIntValidator(50, 20000000, self))
        self.baud_combo.setCurrentText(str(settings.value("serial/baud", 115200, type=int)))
        self.baud_combo.activated.connect(lambda _i: self._baud_changed())
        self.baud_combo.lineEdit().editingFinished.connect(self._baud_changed)
        self.connect_btn = QPushButton("Connect")
        self.connect_btn.setMinimumWidth(96)
        self.connect_btn.clicked.connect(lambda _c=False: self.toggle_connection())
        self.reset_btn = QToolButton()
        self.reset_btn.setText("Reset board")
        self.reset_btn.setToolTip("Restart the board through the RTS line, like the EN/reset button")
        self.reset_btn.clicked.connect(lambda _c=False: self.reset_board())
        self.autoscroll = QCheckBox("Auto-scroll")
        self.autoscroll.setChecked(settings.value("serial/autoscroll", True, type=bool))
        self.autoscroll.toggled.connect(lambda on: self.settings.setValue("serial/autoscroll", on))
        self.timestamps = QCheckBox("Timestamps")
        self.timestamps.setChecked(settings.value("serial/timestamps", False, type=bool))
        self.timestamps.toggled.connect(lambda on: self.settings.setValue("serial/timestamps", on))
        clear = QToolButton()
        clear.setText("Clear")
        clear.clicked.connect(lambda _c=False: self.view.clear())
        top.addWidget(QLabel("Port"))
        top.addWidget(self.port_combo, 1)
        top.addWidget(refresh)
        top.addSpacing(6)
        top.addWidget(QLabel("Baud"))
        top.addWidget(self.baud_combo)
        top.addWidget(self.connect_btn)
        top.addWidget(self.reset_btn)
        top.addStretch(1)
        top.addWidget(self.autoscroll)
        top.addWidget(self.timestamps)
        top.addWidget(clear)
        lay.addLayout(top)

        self.view = QPlainTextEdit()
        self.view.setObjectName("serialview")
        self.view.setReadOnly(True)
        self.view.setUndoRedoEnabled(False)
        self.view.setFrameShape(QFrame.Shape.NoFrame)
        self.view.setMaximumBlockCount(20000)
        lay.addWidget(self.view, 1)

        bottom = QHBoxLayout()
        bottom.setSpacing(6)
        self.send_edit = QLineEdit()
        self.send_edit.setPlaceholderText("Message to send (Enter)")
        self.send_edit.returnPressed.connect(self.send)
        self.ending = QComboBox()
        for name, _e in LINE_ENDINGS:
            self.ending.addItem(name)
        self.ending.setCurrentText(settings.value("serial/ending", "Newline"))
        self.ending.activated.connect(lambda _i: self.settings.setValue("serial/ending", self.ending.currentText()))
        self.send_btn = QPushButton("Send")
        self.send_btn.clicked.connect(lambda _c=False: self.send())
        bottom.addWidget(self.send_edit, 1)
        bottom.addWidget(self.ending)
        bottom.addWidget(self.send_btn)
        lay.addLayout(bottom)

        if not HAVE_SERIAL:
            for w in (self.port_combo, refresh, self.baud_combo, self.connect_btn, self.send_edit,
                      self.ending, self.send_btn):
                w.setEnabled(False)
            self.note("The serial monitor needs pyserial (the Python serial port library).\n" + pyserial_hint())
        else:
            self.refresh_ports()
        self._update_ui()

    # ---- state
    def is_connected(self):
        return self.port is not None

    def current_device(self):
        return self.port_combo.currentData() or ""

    def set_font(self, font):
        self.view.setFont(font)

    def _update_ui(self):
        on = self.is_connected()
        self.connect_btn.setText("Disconnect" if on else "Connect")
        self.reset_btn.setEnabled(on)
        self.send_btn.setEnabled(on)
        self.send_edit.setEnabled(HAVE_SERIAL)

    # ---- ports
    def refresh_ports(self, prefer=None):
        if not HAVE_SERIAL:
            return
        current = prefer or (self.port.port if self.port is not None else None) \
            or self.current_device() or self.settings.value("serial/port", "")
        try:
            ports = describe_ports(serial.tools.list_ports.comports())
        except Exception:                       # listing ports must never take the IDE down
            ports = []
        self.port_combo.blockSignals(True)
        self.port_combo.clear()
        for dev, label, _esp in ports:
            self.port_combo.addItem(label, dev)
        if not ports:
            self.port_combo.addItem("(no serial ports found - plug in the board and press \u27f3)", "")
        idx = self.port_combo.findData(current) if current else -1
        if idx < 0:
            idx = 0                             # ESP32-like boards are sorted to the top
        self.port_combo.setCurrentIndex(idx)
        self.port_combo.blockSignals(False)

    def _port_chosen(self):
        dev = self.current_device()
        if dev:
            self.settings.setValue("serial/port", dev)
        if self.is_connected() and dev and dev != self.port.port:
            self.disconnect_port(quiet=True)
            self.connect_port()

    def _baud(self):
        try:
            return max(50, int(self.baud_combo.currentText()))
        except ValueError:
            return 115200

    def _baud_changed(self):
        baud = self._baud()
        self.settings.setValue("serial/baud", baud)
        if self.is_connected() and self.port.baudrate != baud:
            try:
                self.port.baudrate = baud
                self.note(f"Baud rate changed to {baud}")
            except (serial.SerialException, OSError, ValueError) as exc:
                self.note(f"Could not change the baud rate: {exc}")

    # ---- connect / disconnect
    def toggle_connection(self):
        if self.is_connected():
            self.disconnect_port()
        else:
            self.connect_port()

    def connect_port(self, quiet=False):
        if not HAVE_SERIAL or self.is_connected():
            return self.is_connected()
        dev = self.current_device()
        if not dev:
            if not quiet:
                self.note("No serial port selected")
            return False
        baud = self._baud()
        try:
            s = serial.Serial()
            s.port = dev
            s.baudrate = baud
            s.timeout = 0
            s.dtr = False                       # don't reset the board or hold it in download mode
            s.rts = False
            s.open()
        except (serial.SerialException, OSError, ValueError) as exc:
            if not quiet:
                hint = ""
                if "ermission" in str(exc) and sys.platform.startswith("linux"):
                    hint = "\n    Fix: sudo usermod -aG dialout $USER   (then log out and back in)"
                elif "busy" in str(exc).lower():
                    hint = "\n    Another program is using this port (Arduino IDE, a monitor, an upload?)"
                self.note(f"Could not open {dev}: {exc}{hint}")
            return False
        self.port = s
        self.stream = SerialStream()
        self.settings.setValue("serial/port", dev)
        self.settings.setValue("serial/baud", baud)
        self.note(f"Connected to {dev} at {baud} baud")
        self.timer.start()
        self._update_ui()
        self.connected_changed.emit(True)
        return True

    def disconnect_port(self, reason="Disconnected", quiet=False):
        self.timer.stop()
        if self.port is not None:
            try:
                self.port.close()
            except Exception:
                pass
            self.port = None
            if not quiet:
                self.note(reason)
            self.connected_changed.emit(False)
        self._update_ui()

    def _poll(self):
        if self.port is None:
            return
        try:
            n = self.port.in_waiting
            data = self.port.read(min(n, 65536)) if n else b""
        except (serial.SerialException, OSError, TypeError) as exc:
            self.disconnect_port(f"Connection lost ({exc}). Board unplugged?")
            return
        if data:
            self._append(self.stream.feed(data, self.timestamps.isChecked()))

    # ---- uploads need the port: release it, and come back afterwards
    def release_for_upload(self):
        if not self.is_connected():
            return False
        self._resume_dev = self.port.port
        self.disconnect_port("Port released for the upload")
        return True

    def resume_after_upload(self):
        if self._resume_dev:
            self._resume_tries = 12             # up to ~6 s: the board may need a moment to reappear
            self._try_resume()

    def _try_resume(self):
        if self.is_connected() or not self._resume_dev:
            return
        self.refresh_ports(prefer=self._resume_dev)
        if self.current_device() == self._resume_dev and self.connect_port(quiet=True):
            self._resume_dev = None
            return
        self._resume_tries -= 1
        if self._resume_tries > 0:
            QTimer.singleShot(500, self._try_resume)
        else:
            self.note(f"Could not reconnect to {self._resume_dev}")
            self._resume_dev = None

    # ---- actions
    def reset_board(self):
        if self.port is None:
            return
        try:
            self.port.rts = True                # EN low: board held in reset
        except (serial.SerialException, OSError) as exc:
            self.note(f"Reset failed: {exc}")
            return
        self.note("Reset")

        def release():
            if self.port is not None:
                try:
                    self.port.reset_input_buffer()
                    self.port.rts = False       # EN high: board starts
                except (serial.SerialException, OSError):
                    pass
        QTimer.singleShot(100, release)

    def send(self):
        if self.port is None:
            return
        ending = dict(LINE_ENDINGS).get(self.ending.currentText(), "\n")
        try:
            self.port.write((self.send_edit.text() + ending).encode("utf-8"))
        except (serial.SerialException, OSError) as exc:
            self.disconnect_port(f"Could not send ({exc})")
            return
        self.send_edit.clear()

    # ---- output
    def note(self, text):
        """A dim status line between the data, like '-- Connected --'."""
        if not self.stream.at_line_start:
            self._append([("\n", ANSI_RESET)])
        self._append([(f"\u2014 {text} \u2014\n", (THEME["fg_dim"], None, False, False, True, False))])
        self.stream.at_line_start = True

    def _append(self, segments):
        sb = self.view.verticalScrollBar()
        cur = QTextCursor(self.view.document())
        cur.movePosition(QTextCursor.MoveOperation.End)
        for seg, (fg, bg, bold, dim, italic, under) in segments:
            fmt = QTextCharFormat()
            color = QColor(fg or THEME["fg"])
            fmt.setForeground(color.darker(150) if dim else color)
            if bg:
                fmt.setBackground(QColor(bg))
            if bold:
                fmt.setFontWeight(QFont.Weight.Bold)
            if italic:
                fmt.setFontItalic(True)
            if under:
                fmt.setFontUnderline(True)
            cur.insertText(seg, fmt)
        if self.autoscroll.isChecked():
            sb.setValue(sb.maximum())


class CalculatorPanel(QWidget):
    """Programmer's calculator: HEX / DEC / BIN, word size, + - * / mod, and/or/xor/not, shifts."""
    insert_requested = Signal(int, int)        # value, base
    message = Signal(str)

    KEYS = [  # (label, action, row, col, rowspan, colspan, style)
        ("Lsh", "op:<<", 0, 0, 1, 1, "op"), ("Rsh", "op:>>", 0, 1, 1, 1, "op"),
        ("And", "op:&", 0, 2, 1, 1, "op"), ("Or", "op:|", 0, 3, 1, 1, "op"),
        ("Xor", "op:^", 0, 4, 1, 1, "op"), ("Not", "not", 0, 5, 1, 1, "op"),
        ("A", "d:A", 1, 0, 1, 1, "hex"), ("B", "d:B", 1, 1, 1, 1, "hex"),
        ("(", "(", 1, 2, 1, 1, "op"), (")", ")", 1, 3, 1, 1, "op"),
        ("\u232b", "bs", 1, 4, 1, 1, "op"), ("\xf7", "op:/", 1, 5, 1, 1, "op"),
        ("C", "d:C", 2, 0, 1, 1, "hex"), ("D", "d:D", 2, 1, 1, 1, "hex"),
        ("7", "d:7", 2, 2, 1, 1, "digit"), ("8", "d:8", 2, 3, 1, 1, "digit"),
        ("9", "d:9", 2, 4, 1, 1, "digit"), ("\xd7", "op:*", 2, 5, 1, 1, "op"),
        ("E", "d:E", 3, 0, 1, 1, "hex"), ("F", "d:F", 3, 1, 1, 1, "hex"),
        ("4", "d:4", 3, 2, 1, 1, "digit"), ("5", "d:5", 3, 3, 1, 1, "digit"),
        ("6", "d:6", 3, 4, 1, 1, "digit"), ("\u2212", "op:-", 3, 5, 1, 1, "op"),
        ("CE", "ce", 4, 0, 1, 1, "op"), ("AC", "ac", 4, 1, 1, 1, "op"),
        ("1", "d:1", 4, 2, 1, 1, "digit"), ("2", "d:2", 4, 3, 1, 1, "digit"),
        ("3", "d:3", 4, 4, 1, 1, "digit"), ("+", "op:+", 4, 5, 1, 1, "op"),
        ("Mod", "op:%", 5, 0, 1, 1, "op"), ("\xb1", "neg", 5, 1, 1, 1, "op"),
        ("0", "d:0", 5, 2, 1, 2, "digit"), ("=", "=", 5, 4, 1, 2, "equals"),
    ]

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        bits = settings.value("calc/bits", 16, type=int)
        self.engine = CalcEngine(10,                           # always starts in DEC
                                 bits if bits in dict((b, n) for n, b in CALC_SIZES) else 16)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        t = THEME
        self.setStyleSheet(f"""
            CalculatorPanel QPushButton {{ background: #26282c; color: {t['fg']}; border: none;
                border-radius: 4px; min-height: 30px; min-width: 30px; padding: 0 2px; }}
            CalculatorPanel QPushButton:hover {{ background: #30333a; }}
            CalculatorPanel QPushButton:pressed {{ background: #3a3e46; }}
            CalculatorPanel QPushButton:disabled {{ background: #1f2023; color: #464a52; }}
            CalculatorPanel QPushButton[kind="digit"] {{ background: #2f333a; font-weight: bold; }}
            CalculatorPanel QPushButton[kind="digit"]:hover {{ background: #393e46; }}
            CalculatorPanel QPushButton[kind="hex"] {{ background: #2b2e34; font-weight: bold; }}
            CalculatorPanel QPushButton[kind="equals"] {{ background: {t['accent']}; color: #ffffff;
                font-weight: bold; }}
            CalculatorPanel QPushButton[kind="equals"]:hover {{ background: #5d9be0; }}
        """)
        mono = monospace_font(11)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        self.expr = QLabel("")
        self.expr.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.expr.setStyleSheet(f"color: {t['fg_dim']};")
        self.expr.setFont(mono)
        self.expr.setMinimumWidth(10)
        self.big = QLabel("0")
        self.big.setAlignment(Qt.AlignmentFlag.AlignRight)
        big_font = monospace_font(20)
        big_font.setBold(True)
        self.big.setFont(big_font)
        self.big.setMinimumWidth(10)
        for lbl in (self.expr, self.big):      # long numbers must not widen the panel
            lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lay.addWidget(self.expr)
        lay.addWidget(self.big)

        self.rows = {}
        for name, base in (("DEC", 10), ("HEX", 16), ("BIN", 2)):
            row = BaseRow(name)
            row.value.setFont(mono)
            row.name.setFont(mono)
            row.clicked.connect(lambda b=base: self.set_base(b))
            row.double_clicked.connect(lambda b=base: self.copy(b))
            lay.addWidget(row)
            self.rows[base] = row

        tools = QHBoxLayout()
        tools.setSpacing(4)
        self.size_btn = QToolButton()
        self.size_btn.setToolTip("Word size: click to change")
        self.size_btn.clicked.connect(lambda _c=False: self.next_size())
        copy_btn = QToolButton()
        copy_btn.setText("Copy")
        copy_btn.setToolTip("Copy the value in the selected base (Ctrl+C)")
        copy_btn.clicked.connect(lambda _c=False: self.copy(self.engine.base))
        paste_btn = QToolButton()
        paste_btn.setText("Paste")
        paste_btn.setToolTip("Paste a number such as $D020, 0xFF, %1010 or 53280 (Ctrl+V)")
        paste_btn.clicked.connect(lambda _c=False: self.paste())
        insert_btn = QToolButton()
        insert_btn.setText("Insert")
        insert_btn.setToolTip("Insert the value into the editor, written for its language ($FF, %1010, 0xFF\u2026)")
        insert_btn.clicked.connect(lambda _c=False: self.insert_requested.emit(self.engine.value, self.engine.base))
        tools.addWidget(self.size_btn)
        tools.addStretch(1)
        for b in (copy_btn, paste_btn, insert_btn):
            tools.addWidget(b)
        lay.addLayout(tools)

        grid = QGridLayout()
        grid.setSpacing(3)
        self.digit_buttons = {}
        for label, action, r, c, rs, cs, kind in self.KEYS:
            btn = QPushButton(label)
            btn.setProperty("kind", kind)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            btn.setFixedHeight(30)
            btn.clicked.connect(lambda _c=False, a=action: self.press(a))
            grid.addWidget(btn, r, c, rs, cs)
            if action.startswith("d:"):
                self.digit_buttons[action[2:]] = btn
        lay.addLayout(grid)
        lay.addStretch(1)
        self.refresh()

    # actions
    def press(self, action):
        e = self.engine
        if action.startswith("d:"):
            e.digit(action[2:])
        elif action.startswith("op:"):
            e.operator(action[3:])
        elif action == "=":
            e.equals()
        elif action == "(":
            e.open_paren()
        elif action == ")":
            e.close_paren()
        elif action == "bs":
            e.backspace()
        elif action == "ce":
            e.clear_entry()
        elif action == "ac":
            e.clear_all()
        elif action in ("not", "neg"):
            e.unary(action)
        self.setFocus()
        self.refresh()

    def set_base(self, base):
        self.engine.base = base
        self.setFocus()
        self.refresh()

    def next_size(self):
        bits = [b for _n, b in CALC_SIZES]
        nxt = bits[(bits.index(self.engine.bits) + 1) % len(bits)] if self.engine.bits in bits else 16
        self.engine.set_bits(nxt)
        self.settings.setValue("calc/bits", nxt)
        self.refresh()

    def copy(self, base):
        text = format_number(self.engine.value, base, group=False)
        QApplication.clipboard().setText(text)
        self.message.emit(f"Copied {text}")

    def paste(self):
        value = parse_number(QApplication.clipboard().text())
        if value is None:
            self.message.emit("Clipboard does not contain a number")
            return
        self.engine.set_value(value)
        self.setFocus()
        self.refresh()

    def keyPressEvent(self, e):
        key, text = e.key(), e.text()
        ctrl = bool(e.modifiers() & Qt.KeyboardModifier.ControlModifier)
        ops = {"+": "op:+", "-": "op:-", "*": "op:*", "/": "op:/", "%": "op:%", "&": "op:&",
               "|": "op:|", "^": "op:^", "<": "op:<<", ">": "op:>>", "~": "not", "!": "not",
               "(": "(", ")": ")", "=": "="}
        if ctrl and key == Qt.Key.Key_C:
            self.copy(self.engine.base)
        elif ctrl and key == Qt.Key.Key_V:
            self.paste()
        elif ctrl:
            super().keyPressEvent(e)
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.press("=")
        elif key == Qt.Key.Key_Backspace:
            self.press("bs")
        elif key == Qt.Key.Key_Escape:
            self.press("ac")
        elif key == Qt.Key.Key_Delete:
            self.press("ce")
        elif text and text.upper() in CALC_DIGITS[16]:
            self.press("d:" + text.upper())
        elif text in ops:
            self.press(ops[text])
        else:
            super().keyPressEvent(e)

    def mousePressEvent(self, e):
        self.setFocus()
        super().mousePressEvent(e)

    def refresh(self):
        e = self.engine
        self.expr.setText(e.expression_text())
        self.expr.setToolTip(e.expression_text())
        if e.error:
            self.big.setText(e.error)
        else:
            self.big.setText(format_number(e.value, e.base))
        for base, row in self.rows.items():
            text = format_number(e.value, base)
            if base == 10 and e.signed() < 0:
                text += f"  ({e.signed()})"
            row.value.setText(text)
            row.set_active(base == e.base)
        valid = CALC_DIGITS[e.base]
        for d, btn in self.digit_buttons.items():
            btn.setEnabled(d in valid)
        name = next((n for n, b in CALC_SIZES if b == e.bits), "?")
        self.size_btn.setText(f"{name} \xb7 {e.bits}-bit")


def format_for_language(value: int, base: int, syntax: str) -> str:
    """How a number is written in the editor's language."""
    if base == 16:
        return ("0x%X" if syntax == CPP else "$%X") % value
    if base == 2:
        return ("0b" if syntax == CPP else "%") + bin(value)[2:]
    return str(value)


class SidePanel(QWidget):
    """Right-hand panel: the calculator on top at a fixed height, the label list
    taking all the room below it. One panel, so the two always stay together."""

    def __init__(self, calculator, labels, parent=None):
        super().__init__(parent)
        self.calculator = calculator
        self.labels = labels
        calculator.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.labels_header = QLabel("Labels")
        self.labels_header.setContentsMargins(8, 6, 8, 0)
        self.labels_header.setStyleSheet(f"color: #9aa0aa; border-top: 1px solid {THEME['border']};"
                                         f" padding-top: 5px;")
        self.filler = QWidget()                 # takes the room when the label list is hidden
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(calculator)
        lay.addWidget(self.labels_header)
        lay.addWidget(labels, 1)
        lay.addWidget(self.filler, 1)

    def set_parts(self, calc_on, labels_on):
        self.calculator.setVisible(calc_on)
        self.labels.setVisible(labels_on)
        self.labels_header.setVisible(calc_on and labels_on)
        self.filler.setVisible(calc_on and not labels_on)


class AboutDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"About {APP_NAME}")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(24, 24, 24, 18)
        lay.setSpacing(22)
        icon = QApplication.windowIcon()
        if not icon.isNull():
            pic = QLabel()
            pic.setPixmap(icon.pixmap(96, 96))
            pic.setAlignment(Qt.AlignmentFlag.AlignTop)
            lay.addWidget(pic)
        right = QVBoxLayout()
        t = THEME
        text = QLabel(
            f"<h2 style='margin:0'>{APP_NAME} <span style='color:{t['fg_dim']}; font-weight:normal'>"
            f"{APP_VERSION}</span></h2>"
            f"<p>A dark-themed Linux IDE for 6502 and Z80 assembly<br>"
            f"and ESP32 / Arduino sketches.</p>"
            f"<p><a style='color:{t['accent']}' href='{APP_URL}'>{APP_URL}</a></p>"
            f"<p style='color:{t['fg_dim']}'>Free and unencumbered software, released into the<br>"
            f"public domain (<a style='color:{t['accent']}' href='https://unlicense.org'>The Unlicense</a>)."
            f" Use it for anything.</p>"
            f"<p style='color:{t['fg_dim']}; font-size:small'>Python {sys.version.split()[0]} \u00b7 "
            f"Qt {qVersion()}</p>")
        text.setTextFormat(Qt.TextFormat.RichText)
        text.setOpenExternalLinks(True)
        text.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        right.addWidget(text)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        right.addWidget(buttons)
        lay.addLayout(right)


class MainWindow(QMainWindow):
    def __init__(self, files):
        super().__init__()
        self.settings = QSettings(APP_ID, APP_ID)
        if not self.settings.allKeys():         # first start after the rename: take over old settings
            old = QSettings(OLD_APP_ID, OLD_APP_ID)
            for key in old.allKeys():
                self.settings.setValue(key, old.value(key))
        self.font_size = self.settings.value("font_size", 11, type=int)
        self.syntax_overrides = self._json_setting("syntax_overrides", {})
        self.legacy_build_scripts = self._json_setting("build_scripts", {})   # old per-folder choice
        self.scripts = ScriptConfig()
        self.current_action = "build"
        self.recent = self._json_setting("recent_files", [])
        self.proc: Optional[QProcess] = None
        self._serial_resume = False
        self._stopped = False
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.build_start = 0.0
        self.untitled_counter = 0
        self.nav_back: list = []
        self.error_map: dict = {}
        self._checking = False

        self.setWindowTitle(APP_NAME)
        self.resize(1320, 860)

        # central: tabs + find bar
        self.tabs = EditorTabs()
        self.tabs.tabCloseRequested.connect(self.close_tab)
        self.tabs.currentChanged.connect(lambda _i: self.on_tab_changed())
        self.find_bar = FindBar(self)
        self.find_bar.hide()
        central = QWidget()
        v = QVBoxLayout(central)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        v.addWidget(self.tabs)
        v.addWidget(self.find_bar)
        self.setCentralWidget(central)

        # docks
        self.label_panel = LabelPanel()
        self.label_panel.label_activated.connect(self.jump_to_line)
        self.calculator = CalculatorPanel(self.settings)
        self.calculator.insert_requested.connect(self.insert_number)
        self.calculator.message.connect(lambda text: self.statusBar().showMessage(text, 2500))
        self.side = SidePanel(self.calculator, self.label_panel)
        self.side_dock = QDockWidget("Labels", self)
        self.side_dock.setObjectName("side_dock")
        self.side_dock.setWidget(self.side)
        # fixed in place: no moving, floating or closing (Ctrl+K / Ctrl+L switch the parts)
        self.side_dock.setFeatures(QDockWidget.DockWidgetFeature.NoDockWidgetFeatures)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.side_dock)
        self._labels_title = "Labels"

        # bottom: Output and Serial Monitor, each its own panel (tabs, detachable)
        self.output = OutputView()
        self.output.location_clicked.connect(self.open_location)
        self.output_dock = QDockWidget("Output", self)
        self.output_dock.setObjectName("output_dock")
        self.output_dock.setWidget(self.output)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, self.output_dock)
        self.serial = SerialPanel(self.settings)
        self.serial_dock = QDockWidget("Serial Monitor", self)
        self.serial_dock.setObjectName("serial_dock")
        self.serial_dock.setWidget(self.serial)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, self.serial_dock)
        self.tabifyDockWidget(self.output_dock, self.serial_dock)
        for dock in (self.output_dock, self.serial_dock):     # fixed in place, can only be closed
            dock.setFeatures(QDockWidget.DockWidgetFeature.DockWidgetClosable)
        self.setTabPosition(Qt.DockWidgetArea.BottomDockWidgetArea, QTabWidget.TabPosition.North)
        self.output_dock.raise_()
        self.serial.connected_changed.connect(lambda on: self.serial_dock.setWindowTitle(
            "Serial Monitor \u25cf" if on else "Serial Monitor"))
        self.setCorner(Qt.Corner.BottomRightCorner, Qt.DockWidgetArea.RightDockWidgetArea)
        self.setCorner(Qt.Corner.BottomLeftCorner, Qt.DockWidgetArea.BottomDockWidgetArea)


        self.label_timer = QTimer(self)
        self.label_timer.setSingleShot(True)
        self.label_timer.setInterval(300)
        self.label_timer.timeout.connect(self.refresh_labels)

        self._build_actions()
        self._build_menus()
        self._build_toolbar()
        self._build_statusbar()
        self.apply_font()

        geom = self.settings.value("geometry")
        state = self.settings.value("window_state")
        if geom is not None:
            self.restoreGeometry(geom)
        if state is not None and self.settings.value("layout/v4", False, type=bool):
            self.restoreState(state)
        else:                                  # first start, or a layout from an older version
            self.resizeDocks([self.side_dock], [270], Qt.Orientation.Horizontal)
            self.resizeDocks([self.output_dock], [210], Qt.Orientation.Vertical)
        self.settings.setValue("layout/v4", True)
        for dock in (self.side_dock, self.output_dock, self.serial_dock):
            if dock.isFloating():              # a layout saved while panels could still float
                dock.setFloating(False)
        self._apply_side()                     # which parts of the right-hand panel are shown

        if files:
            self.open_files(files)
        else:
            session = self._json_setting("session_files", [])
            for f in session:
                if os.path.isfile(f):
                    self.open_file(f)
            idx = self.settings.value("session_index", 0, type=int)
            if 0 <= idx < self.tabs.count():
                self.tabs.setCurrentIndex(idx)
            self._restore_split()
        if self.tabs.count() == 0:
            self.new_file()
        self.update_actions()
        QApplication.instance().applicationStateChanged.connect(self._on_app_state)

    # settings helpers
    def _json_setting(self, key, default):
        raw = self.settings.value(key, "")
        try:
            val = json.loads(raw) if raw else default
            return val if isinstance(val, type(default)) else default
        except (TypeError, ValueError):
            return default

    def _save_json(self, key, value):
        self.settings.setValue(key, json.dumps(value))

    # -- actions & menus --
    def _act(self, text, slot, shortcut=None, icon=None, checkable=False):
        a = QAction(text, self)
        if icon is not None:
            a.setIcon(self.style().standardIcon(icon))
        if shortcut:
            if isinstance(shortcut, (list, tuple)):
                a.setShortcuts([QKeySequence(s) for s in shortcut])
            else:
                a.setShortcut(QKeySequence(shortcut))
        a.setCheckable(checkable)
        a.triggered.connect(lambda _checked=False: slot())
        self.addAction(a)
        return a

    def _build_actions(self):
        SP = QStyle.StandardPixmap
        self.a_new = self._act("&New", self.new_file, "Ctrl+N", SP.SP_FileIcon)
        self.a_open = self._act("&Open\u2026", self.open_dialog, "Ctrl+O", SP.SP_DirOpenIcon)
        self.a_save = self._act("&Save", lambda: self._save_current(), "Ctrl+S", SP.SP_DialogSaveButton)
        self.a_save_as = self._act("Save &As\u2026", lambda: self._save_current(True), "Ctrl+Shift+S")
        self.a_save_all = self._act("Save A&ll", self.save_all, "Ctrl+Alt+S")
        self.a_close = self._act("&Close Tab", lambda: self.close_tab(self.tabs.currentIndex()), "Ctrl+W")
        self.a_quit = self._act("&Quit", self.close, "Ctrl+Q")

        self.a_find = self._act("&Find\u2026", lambda: self.find_bar.open_bar(False), "Ctrl+F")
        self.a_replace = self._act("&Replace\u2026", lambda: self.find_bar.open_bar(True), "Ctrl+H")
        self.a_find_next = self._act("Find &Next", lambda: self.find_bar.find(False), "F3")
        self.a_find_prev = self._act("Find &Previous", lambda: self.find_bar.find(True), "Shift+F3")
        self.a_goto_line = self._act("&Go to Line\u2026", self.goto_line_dialog, "Ctrl+G")
        self.a_comment = self._act("Toggle &Comment", lambda: self._with_editor(lambda e: e.toggle_comment()),
                                   "Ctrl+/")
        self.a_match = self._act("Go to &Matching Bracket", lambda: self._with_editor(
            lambda e: e.goto_matching_bracket()), "Ctrl+Shift+\\")
        self.a_goto_def = self._act("Go to &Definition", lambda: self._with_editor(
            lambda e: e.request_goto_at_cursor()), "F12")
        self.a_back = self._act("Navigate &Back", self.go_back, "Alt+Left")

        self.a_build = self._act("&Build", lambda: self.run_action("build"), ["F5", "Ctrl+B"], SP.SP_MediaPlay)
        self.a_program = self._act("&Program", lambda: self.run_action("program"), ["F6", "Ctrl+U"],
                                   SP.SP_ArrowUp)
        self.a_stop = self._act("&Stop", self.stop_build, "Shift+F5", SP.SP_MediaStop)
        self.a_scripts = self._act("&Scripts for This File\u2026", lambda: self._with_editor(
            lambda e: self.edit_scripts(e)), "Ctrl+Shift+B")
        self.a_clear_output = self._act("&Clear Output", self.output.clear)

        self.a_zoom_in = self._act("Zoom &In", lambda: self.zoom(1), ["Ctrl+=", "Ctrl++"])
        self.a_zoom_out = self._act("Zoom &Out", lambda: self.zoom(-1), "Ctrl+-")
        self.a_zoom_reset = self._act("&Reset Zoom", lambda: self.zoom(0), "Ctrl+0")

        self.syntax_group = QActionGroup(self)
        self.syntax_actions = {}
        for mode, text in (("auto", "&Auto-detect"), (KICK, "&KickAssembler (6502)"),
                           (SJASM, "&SjASMPlus (Z80)"), (CPP, "&C / C++ (Arduino)")):
            a = QAction(text, self)
            a.setCheckable(True)
            a.triggered.connect(lambda _c=False, m=mode: self.set_syntax_mode(m))
            self.syntax_group.addAction(a)
            self.syntax_actions[mode] = a

    def _build_menus(self):
        mb = self.menuBar()
        m = mb.addMenu("&File")
        m.addActions([self.a_new, self.a_open])
        self.recent_menu = m.addMenu("Open &Recent")
        self.recent_menu.aboutToShow.connect(self._fill_recent_menu)
        m.addSeparator()
        m.addActions([self.a_save, self.a_save_as, self.a_save_all])
        m.addSeparator()
        m.addActions([self.a_close, self.a_quit])

        m = mb.addMenu("&Edit")
        undo = m.addAction("&Undo", lambda: self._with_editor(lambda e: e.undo()))
        undo.setShortcut(QKeySequence.StandardKey.Undo)
        redo = m.addAction("&Redo", lambda: self._with_editor(lambda e: e.redo()))
        redo.setShortcut(QKeySequence.StandardKey.Redo)
        m.addSeparator()
        m.addActions([self.a_find, self.a_replace, self.a_find_next, self.a_find_prev])
        m.addSeparator()
        m.addActions([self.a_goto_line, self.a_match, self.a_goto_def, self.a_back])
        m.addSeparator()
        m.addAction(self.a_comment)

        m = mb.addMenu("&Syntax")
        m.addActions(list(self.syntax_actions.values()))

        m = mb.addMenu("&Build")
        m.addActions([self.a_build, self.a_program, self.a_stop])
        m.addSeparator()
        m.addAction(self.a_scripts)
        m.addSeparator()
        m.addAction(self.a_clear_output)

        m = mb.addMenu("&View")
        m.addActions([self.a_zoom_in, self.a_zoom_out, self.a_zoom_reset])
        m.addSeparator()
        labels_toggle = QAction("&Labels / Symbols", self)
        labels_toggle.setCheckable(True)
        labels_toggle.setChecked(self.settings.value("panel/labels", True, type=bool))
        labels_toggle.setShortcut(QKeySequence("Ctrl+L"))
        labels_toggle.toggled.connect(lambda _on: self._apply_side())
        self.labels_toggle = labels_toggle
        output_toggle = self.output_dock.toggleViewAction()
        output_toggle.setShortcut(QKeySequence("Ctrl+J"))
        serial_act = m.addAction("Serial &Monitor", lambda: self.show_bottom(1, focus=True))
        serial_act.setShortcut(QKeySequence("Ctrl+Shift+M"))
        output_toggle.setText("&Output")
        m.addSeparator()
        unsplit = m.addAction("Close &Split", lambda: self.tabs.close_split())
        unsplit.setShortcut(QKeySequence("Ctrl+Alt+W"))
        left = m.addAction("Focus &Left Pane", lambda: self.tabs.focus_pane(0))
        left.setShortcut(QKeySequence("Ctrl+1"))
        right = m.addAction("Focus &Right Pane", lambda: self.tabs.focus_pane(1))
        right.setShortcut(QKeySequence("Ctrl+2"))
        m.addSeparator()
        calc_toggle = QAction("&Calculator", self)
        calc_toggle.setCheckable(True)
        calc_toggle.setChecked(self.settings.value("panel/calc", False, type=bool))
        calc_toggle.setShortcut(QKeySequence("Ctrl+K"))
        calc_toggle.setToolTip("Programmer's calculator (Ctrl+K)")
        calc_toggle.toggled.connect(lambda _on: self._apply_side())
        calc_toggle.toggled.connect(lambda on: on and QTimer.singleShot(0, self._calculator_opened))
        self.calc_toggle = calc_toggle
        m.addActions([labels_toggle, output_toggle, calc_toggle])

        m = mb.addMenu("&Help")
        m.addAction(f"&About {APP_NAME}", self.show_about)

    def _apply_side(self):
        """Show the calculator and/or label list in the right-hand panel."""
        calc_on = self.calc_toggle.isChecked()
        labels_on = self.labels_toggle.isChecked()
        self.side.set_parts(calc_on, labels_on)
        self.side_dock.setVisible(calc_on or labels_on)
        self.settings.setValue("panel/calc", calc_on)
        self.settings.setValue("panel/labels", labels_on)
        self._update_side_title()

    def _update_side_title(self):
        self.side.labels_header.setText(self._labels_title)
        if self.calc_toggle.isChecked():
            self.side_dock.setWindowTitle("Calculator")
        else:
            self.side_dock.setWindowTitle(self._labels_title)

    def _calculator_opened(self):
        self.calculator.set_base(10)           # DEC selected every time it is opened
        self.calculator.setFocus()

    def _restore_split(self):
        split = self._json_setting("session_split", {})
        right = split.get("right") or ""
        for ed in self.editors():
            if right and ed.path == right:
                self.tabs.show_in_other_pane(self.tabs.indexOf(ed))
                self.tabs.focus_pane(1 if split.get("active") == 1 else 0)
                break

    def show_bottom(self, tab, focus=False):
        """Bring the Output (0) or Serial Monitor (1) panel to the front."""
        dock = self.serial_dock if tab == 1 else self.output_dock
        dock.show()
        dock.raise_()
        if focus and tab == 1:
            self.serial.send_edit.setFocus()

    def insert_number(self, value, base):
        ed = self.current_editor()
        if ed is None:
            return
        ed.insertPlainText(format_for_language(value, base, ed.syntax))
        ed.setFocus()

    def show_about(self):
        dlg = AboutDialog(self)
        dark_titlebar(dlg)
        dlg.exec()

    def _build_toolbar(self):
        tb = self.addToolBar("Main")
        tb.setObjectName("main_toolbar")
        tb.setMovable(False)
        tb.setIconSize(QSize(16, 16))
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        tb.addActions([self.a_new, self.a_open, self.a_save])
        tb.addSeparator()
        tb.addActions([self.a_build, self.a_program, self.a_stop])
        tb.addSeparator()
        tb.addAction(self.a_scripts)
        tb.addSeparator()
        tb.addAction(self.calc_toggle)

    def _build_statusbar(self):
        sb = self.statusBar()
        self.script_label = QLabel("")
        self.syntax_label = QLabel("")
        self.pos_label = QLabel("")
        for w in (self.script_label, self.syntax_label, self.pos_label):
            w.setContentsMargins(10, 0, 10, 0)
            sb.addPermanentWidget(w)

    def _fill_recent_menu(self):
        self.recent_menu.clear()
        items = [p for p in self.recent if os.path.isfile(p)]
        for p in items:
            self.recent_menu.addAction(p, lambda _c=False, p=p: self.open_path(p))
        if not items:
            a = self.recent_menu.addAction("(none)")
            a.setEnabled(False)
        else:
            self.recent_menu.addSeparator()
            self.recent_menu.addAction("Clear List", self._clear_recent)

    def _clear_recent(self):
        self.recent = []
        self._save_json("recent_files", self.recent)

    def _add_recent(self, path):
        self.recent = [path] + [p for p in self.recent if p != path]
        self.recent = self.recent[:15]
        self._save_json("recent_files", self.recent)

    # -- editor management --
    def editors(self):
        return [w for w in (self.tabs.widget(i) for i in range(self.tabs.count())) if isinstance(w, CodeEditor)]

    def current_editor(self) -> Optional[CodeEditor]:
        w = self.tabs.currentWidget()
        return w if isinstance(w, CodeEditor) else None

    def _with_editor(self, fn):
        ed = self.current_editor()
        if ed is not None:
            fn(ed)

    def editor_font(self):
        return monospace_font(self.font_size)

    def create_editor(self, path, text, encoding="utf-8", newline="\n"):
        ed = CodeEditor(path)
        ed.encoding = encoding
        ed.newline = newline
        ed.syntax_mode = self.syntax_overrides.get(path, "auto") if path else "auto"
        ed.syntax = detect_syntax(path, text) if ed.syntax_mode == "auto" else ed.syntax_mode
        ed.highlighter.set_syntax(ed.syntax)
        converted = "\t" in text
        if converted:
            text = text.expandtabs(TAB_WIDTH)
        ed.set_editor_font(self.editor_font())
        ed.setPlainText(text)
        ed.document().setModified(converted)       # tabs converted -> needs saving
        if converted:
            self.statusBar().showMessage(
                f"{os.path.basename(path or '')}: tabs converted to spaces (save to keep)", 5000)
        ed.labels = parse_labels(text, ed.syntax)
        if path:
            try:
                ed.mtime = os.path.getmtime(path)
            except OSError:
                ed.mtime = None
            ed.set_error_lines(self.error_map.get(path, {}))
        ed.document().modificationChanged.connect(lambda _m, ed=ed: self.update_tab_title(ed))
        ed.textChanged.connect(self.label_timer.start)
        ed.cursorPositionChanged.connect(lambda ed=ed: self._on_cursor_moved(ed))
        ed.goto_requested.connect(lambda w, ln, ed=ed: self.goto_definition(ed, w, ln))
        ed.files_dropped.connect(self.open_files)
        ed.zoom_requested.connect(self.zoom)
        idx = self.tabs.addTab(ed, ed.display_name())
        self.update_tab_title(ed)
        self.tabs.setCurrentIndex(idx)
        ed.setFocus()
        return ed

    def new_file(self):
        self.untitled_counter += 1
        ed = self.create_editor(None, "")
        ed.untitled_name = f"untitled-{self.untitled_counter}.asm"
        self.update_tab_title(ed)
        return ed

    def open_dialog(self):
        ed = self.current_editor()
        start = os.path.dirname(ed.path) if ed and ed.path else self.settings.value("last_dir", os.getcwd())
        files, _ = QFileDialog.getOpenFileNames(self, "Open", start, FILE_FILTER)
        self.open_files(files)

    def open_files(self, files):
        for f in files:
            if os.path.isfile(f):
                self.open_path(f)

    def open_path(self, path):
        """Open a file the user picked; an .ino file opens its whole sketch."""
        if path.lower().endswith((".ino", ".pde")):
            return self.open_sketch(path)
        return self.open_file(path)

    def open_sketch(self, path):
        folder = os.path.dirname(os.path.abspath(path))
        main = os.path.join(folder, os.path.basename(folder) + ".ino")
        try:
            names = os.listdir(folder)
        except OSError:
            names = []

        def files(ext):
            return sorted((os.path.join(folder, f) for f in names if f.lower().endswith(ext)
                           and os.path.isfile(os.path.join(folder, f))), key=lambda f: os.path.basename(f).lower())
        inos = files(".ino")
        if main in inos:                        # the main sketch is the first tab
            inos.remove(main)
            inos.insert(0, main)
        for f in inos + files(".h"):            # then the other .ino files, then the .h files
            self.open_file(f)
        return self.open_file(path)             # end on the file that was picked

    def open_file(self, path, line=None, col=0):
        path = os.path.normpath(os.path.abspath(path))
        for ed in self.editors():
            if ed.path == path:
                self.tabs.setCurrentWidget(ed)
                if line is not None:
                    ed.goto_line(line, col)
                return ed
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError as exc:
            QMessageBox.warning(self, "Open failed", f"Could not open {path}:\n{exc}")
            return None
        text, enc, newline = decode_bytes(raw)
        cur = self.current_editor()
        reuse = (cur is not None and cur.path is None and not cur.document().isModified()
                 and not cur.toPlainText())
        ed = self.create_editor(path, text, enc, newline)
        if reuse and cur is not None:
            self.tabs.removeTab(self.tabs.indexOf(cur))
            cur.deleteLater()
        self._add_recent(path)
        self.settings.setValue("last_dir", os.path.dirname(path))
        if line is not None:
            ed.goto_line(line, col)
        return ed

    def update_tab_title(self, ed):
        idx = self.tabs.indexOf(ed)
        if idx < 0:
            return
        modified = ed.document().isModified()
        self.tabs.setTabText(idx, ed.display_name() + (" \u25cf" if modified else ""))
        self.tabs.setTabToolTip(idx, ed.path or ed.untitled_name)
        if ed is self.current_editor():
            self._update_window_title()

    def _update_window_title(self):
        ed = self.current_editor()
        if ed is None:
            self.setWindowTitle(APP_NAME)
            return
        mod = " \u25cf" if ed.document().isModified() else ""
        where = f" \u2014 {os.path.dirname(ed.path)}" if ed.path else ""
        self.setWindowTitle(f"{ed.display_name()}{mod}{where} \u2014 {APP_NAME}")

    def on_tab_changed(self):
        ed = self.current_editor()
        self._update_window_title()
        if ed is None:
            self.label_panel.set_labels([])
            self._labels_title = "Labels"
            self._update_side_title()
            self.pos_label.setText("")
            self.syntax_label.setText("")
            self.script_label.setText("")
            self.update_actions()
            return
        self.syntax_actions[ed.syntax_mode].setChecked(True)
        self._show_labels(ed)
        self._on_cursor_moved(ed)
        self._update_syntax_label(ed)
        self._update_script_label(ed)
        self.update_actions()

    def _update_syntax_label(self, ed):
        auto = " (auto)" if ed.syntax_mode == "auto" else ""
        self.syntax_label.setText(SYNTAX_NAMES[ed.syntax] + auto)

    def _update_script_label(self, ed):
        if not ed.path:
            self.script_label.setText("Save the file to set up Build/Program")
            self.script_label.setToolTip("")
            return
        parts, tips = [], []
        for action in ACTIONS:
            entry = self.scripts.get(ed.path, action)
            name = os.path.basename(entry["script"]) if entry else "\u2013"
            parts.append(f"{action.title()}: {name}")
            if entry:
                tips.append(f"{action.title()}: {entry['script']} {entry.get('args', '')}")
        self.script_label.setText("   ".join(parts))
        self.script_label.setToolTip("\n".join(tips) or "Not set up yet - press F5 / F6")

    def _on_cursor_moved(self, ed):
        if ed is not self.current_editor():
            return
        cur = ed.textCursor()
        self.pos_label.setText(f"Ln {cur.blockNumber() + 1}, Col {cur.positionInBlock() + 1}")
        self.label_panel.sync_to_line(cur.blockNumber())

    def _show_labels(self, ed):
        self.label_panel.set_labels(ed.labels)
        title = "Symbols" if ed.syntax == CPP else "Labels"
        self._labels_title = f"{title} ({len(ed.labels)})"
        self._update_side_title()
        self.label_panel.sync_to_line(ed.textCursor().blockNumber())

    def refresh_labels(self):
        ed = self.current_editor()
        if ed is None:
            return
        text = ed.toPlainText()
        if ed.syntax_mode == "auto":
            syn = detect_syntax(ed.path, text)
            if syn != ed.syntax:
                ed.syntax = syn
                ed.highlighter.set_syntax(syn)
                self._update_syntax_label(ed)
        ed.labels = parse_labels(text, ed.syntax)
        self._show_labels(ed)

    def set_syntax_mode(self, mode):
        ed = self.current_editor()
        if ed is None:
            return
        ed.syntax_mode = mode
        if ed.path:
            if mode == "auto":
                self.syntax_overrides.pop(ed.path, None)
            else:
                self.syntax_overrides[ed.path] = mode
            self._save_json("syntax_overrides", self.syntax_overrides)
        ed.syntax = detect_syntax(ed.path, ed.toPlainText()) if mode == "auto" else mode
        ed.highlighter.set_syntax(ed.syntax)
        self.refresh_labels()
        self._update_syntax_label(ed)

    def zoom(self, delta):
        self.font_size = 11 if delta == 0 else max(6, min(40, self.font_size + delta))
        self.settings.setValue("font_size", self.font_size)
        self.apply_font()

    def apply_font(self):
        font = self.editor_font()
        for ed in self.editors():
            ed.set_editor_font(font)
        out = QFont(font)
        out.setPointSize(max(6, self.font_size - 1))
        self.output.setFont(out)
        self.serial.set_font(out)

    # -- saving / closing --
    def _save_current(self, save_as=False):
        ed = self.current_editor()
        if ed is not None:
            self.save_editor_as(ed) if save_as else self.save_editor(ed)

    def save_editor(self, ed):
        if ed.path is None:
            return self.save_editor_as(ed)
        ed.untabify()
        text = ed.toPlainText()
        if ed.newline != "\n":
            text = text.replace("\n", ed.newline)
        try:
            data = text.encode(ed.encoding)
        except UnicodeEncodeError:
            ed.encoding = "utf-8"
            data = text.encode("utf-8")
        try:
            with open(ed.path, "wb") as fh:
                fh.write(data)
        except OSError as exc:
            QMessageBox.warning(self, "Save failed", f"Could not save {ed.path}:\n{exc}")
            return False
        ed.document().setModified(False)
        try:
            ed.mtime = os.path.getmtime(ed.path)
        except OSError:
            ed.mtime = None
        self.statusBar().showMessage(f"Saved {ed.path}", 2500)
        return True

    def save_editor_as(self, ed):
        start = ed.path or os.path.join(self.settings.value("last_dir", os.getcwd()), ed.untitled_name)
        path, _ = QFileDialog.getSaveFileName(self, "Save As", start, FILE_FILTER)
        if not path:
            return False
        old_path = ed.path
        ed.path = os.path.normpath(os.path.abspath(path))
        self.settings.setValue("last_dir", os.path.dirname(ed.path))
        ok = self.save_editor(ed)
        if ok:
            if old_path and old_path != ed.path and old_path in self.scripts.files:
                self.scripts.copy(old_path, ed.path)
                self.scripts.save()
            self._add_recent(ed.path)
            if ed.syntax_mode == "auto":
                self.refresh_labels()
            self.update_tab_title(ed)
            self._update_script_label(ed)
        return ok

    def save_all(self):
        for ed in self.editors():
            if ed.document().isModified() and ed.path:
                self.save_editor(ed)

    def maybe_save(self, ed):
        if not ed.document().isModified():
            return True
        self.tabs.setCurrentWidget(ed)
        SB = QMessageBox.StandardButton
        r = QMessageBox.question(self, "Unsaved changes", f"Save changes to {ed.display_name()}?",
                                 SB.Save | SB.Discard | SB.Cancel, SB.Save)
        if r == SB.Save:
            return self.save_editor(ed)
        return r == SB.Discard

    def close_tab(self, index):
        ed = self.tabs.widget(index)
        if not isinstance(ed, CodeEditor) or not self.maybe_save(ed):
            return
        self.tabs.removeTab(self.tabs.indexOf(ed))
        self.nav_back = [n for n in self.nav_back if n[0] is not ed]
        ed.deleteLater()
        if self.tabs.count() == 0:
            self.on_tab_changed()

    def closeEvent(self, event):
        for ed in self.editors():
            if not self.maybe_save(ed):
                event.ignore()
                return
        self.serial.disconnect_port(quiet=True)
        if self.proc is not None:
            self.proc.kill()
            self.proc.waitForFinished(1000)
        self._save_json("session_files", [ed.path for ed in self.editors() if ed.path])
        left, right = self.tabs.shown
        self.settings.setValue("session_index", self.tabs.indexOf(left))
        self._save_json("session_split", {
            "right": right.path if right is not None and right.path else "",
            "active": self.tabs.active})
        self.settings.setValue("geometry", self.saveGeometry())
        self.settings.setValue("window_state", self.saveState())
        event.accept()

    # -- navigation --
    def push_nav(self, ed):
        entry = (ed, ed.textCursor().position())
        if not self.nav_back or self.nav_back[-1] != entry:
            self.nav_back.append(entry)
            del self.nav_back[:-100]

    def go_back(self):
        editors = self.editors()
        while self.nav_back:
            ed, pos = self.nav_back.pop()
            if ed in editors:
                self.tabs.setCurrentWidget(ed)
                cur = ed.textCursor()
                cur.setPosition(min(pos, max(0, ed.document().characterCount() - 1)))
                ed.setTextCursor(cur)
                ed.centerCursor()
                ed.setFocus()
                return

    def jump_to_line(self, line):
        ed = self.current_editor()
        if ed is not None:
            self.push_nav(ed)
            ed.goto_line(line, self._label_col(ed, line))

    def _label_col(self, ed, line):
        text = ed.document().findBlockByNumber(line).text()
        return len(text) - len(text.lstrip())

    def goto_line_dialog(self):
        ed = self.current_editor()
        if ed is None:
            return
        n = ed.blockCount()
        line, ok = QInputDialog.getInt(self, "Go to Line", f"Line (1\u2013{n}):",
                                       ed.textCursor().blockNumber() + 1, 1, n)
        if ok:
            self.push_nav(ed)
            ed.goto_line(line - 1)

    def open_location(self, path, line, col):
        cur = self.current_editor()
        if cur is not None:
            self.push_nav(cur)
        ed = self.open_file(path)
        if ed is not None:
            ed.goto_line(line - 1, col - 1)

    def goto_definition(self, ed, word, line):
        hit = find_definition(parse_labels(ed.toPlainText(), ed.syntax), word, line)
        if hit:
            self.push_nav(ed)
            ed.goto_line(hit.line, self._label_col(ed, hit.line))
            return
        for other in self.editors():
            if other is ed:
                continue
            hit = find_definition(parse_labels(other.toPlainText(), other.syntax), word)
            if hit and hit.kind != "local":
                self.push_nav(ed)
                self.tabs.setCurrentWidget(other)
                other.goto_line(hit.line, self._label_col(other, hit.line))
                return
        if ed.path:
            open_paths = {e.path for e in self.editors()}
            exts = CPP_EXTS if ed.syntax == CPP else ASM_EXTS
            for path in self._project_files(os.path.dirname(ed.path), exts):
                if path in open_paths:
                    continue
                try:
                    with open(path, "rb") as fh:
                        text = decode_bytes(fh.read())[0]
                except OSError:
                    continue
                syn = self.syntax_overrides.get(path) or detect_syntax(path, text)
                hit = find_definition(parse_labels(text, syn), word)
                if hit and hit.kind != "local":
                    self.push_nav(ed)
                    target = self.open_file(path)
                    if target is not None:
                        target.goto_line(hit.line, self._label_col(target, hit.line))
                    return
        self.statusBar().showMessage(f"No definition found for '{word}'", 3000)

    def _project_files(self, folder, exts=ASM_EXTS, limit=300):
        found = []
        for root, dirs, files in os.walk(folder):
            depth = root[len(folder):].count(os.sep)
            dirs[:] = [d for d in sorted(dirs) if not d.startswith(".")] if depth < 1 else []
            for f in sorted(files):
                if f.lower().endswith(exts):
                    found.append(os.path.normpath(os.path.join(root, f)))
                    if len(found) >= limit:
                        return found
        return found

    # -- build --
    def _default_entry(self, src, action):
        entry = self.scripts.get(src, action) or self.scripts.sibling(src, action)
        if entry:
            return entry
        folder = os.path.dirname(src)
        names = build_script_candidates(folder, exclude=(os.path.basename(__file__),))
        if action == "build":
            pick = pick_build_script(names, self.legacy_build_scripts.get(folder))
        else:
            pick = next((n for n in PROGRAM_SCRIPTS if n in names), None)
        if pick:      # a script next to the source: same behaviour as before (no arguments)
            return {"script": os.path.join(folder, pick), "args": "", "cwd": "source"}
        return {"script": "", "args": "{file}", "cwd": "source"}

    def edit_scripts(self, ed, focus=None):
        """Show the Build/Program settings for this file. Returns True if saved."""
        if ed.path is None and not self.save_editor_as(ed):
            return False
        assert ed.path is not None
        entries = {a: self._default_entry(ed.path, a) for a in ACTIONS}
        start_dir = self.settings.value("script_dir", "") or os.path.dirname(ed.path)
        dlg = ScriptsDialog(self, ed.path, entries, start_dir, self.scripts.path)
        if focus:
            dlg.focus_action(focus)
        dark_titlebar(dlg)
        if not dlg.exec():
            return False
        for action, entry in dlg.result_entries().items():
            self.scripts.set(ed.path, action, entry)
            if entry:
                self.settings.setValue("script_dir", os.path.dirname(entry["script"]))
        try:
            self.scripts.save()
        except OSError as exc:
            QMessageBox.warning(self, "Could not save settings", f"{self.scripts.path}:\n{exc}")
        self._update_script_label(ed)
        return True

    def run_action(self, action):
        ed = self.current_editor()
        if ed is None:
            return
        if ed.path is None and not self.save_editor_as(ed):
            return
        self.save_all()
        assert ed.path is not None
        entry = self.scripts.get(ed.path, action)
        if entry is None or not os.path.isfile(entry["script"]):
            if entry is not None:
                QMessageBox.warning(self, "Script not found",
                                    f"The {action} script for this file no longer exists:\n{entry['script']}")
            if not self.edit_scripts(ed, focus=action):
                return
            entry = self.scripts.get(ed.path, action)
            if entry is None:
                self.statusBar().showMessage(f"No {action} script set for {ed.display_name()}", 4000)
                return
        self.start_process(action, ed.path, entry)

    def start_process(self, action, src, entry):
        script = entry["script"]
        src_dir = os.path.dirname(src)
        script_dir = os.path.dirname(script)
        cwd = script_dir if entry.get("cwd") == "script" else src_dir
        args = expand_args(entry.get("args", ""), src)
        if script.lower().endswith(".py"):
            program = shutil.which("python3") or sys.executable
            argv = ["-u", script] + args
            shown = ["python3", script] + args
        else:
            program = script
            argv = args
            shown = [script] + args

        self.stop_build(restart=True)
        self.error_map = {}
        for e in self.editors():
            e.set_error_lines({})
        self.output.begin([cwd, src_dir, script_dir])
        self.output_dock.setWindowTitle(f"Output \u2013 {action.title()}")
        self.show_bottom(0)
        if action == "program" and self.serial.release_for_upload():
            self._serial_resume = True          # reconnect the monitor when the upload is done
        self.output.write_line(f"$ cd {shlex.quote(cwd)}", "info")
        self.output.write_line("$ " + " ".join(shlex.quote(a) for a in shown), "cmd")

        p = QProcess(self)
        p.setWorkingDirectory(cwd)
        p.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        env = QProcessEnvironment.systemEnvironment()
        env.insert("PYTHONUNBUFFERED", "1")
        # output goes to a pipe, not a terminal: ask tools to use colours anyway
        env.insert("FORCE_COLOR", "1")
        env.insert("CLICOLOR_FORCE", "1")
        env.insert("PY_COLORS", "1")
        env.insert("BANKSWITCH", "1")
        env.insert("ASMIDE", "1")               # old name, so existing scripts keep working
        if not env.value("TERM") or env.value("TERM") == "dumb":
            env.insert("TERM", "xterm-256color")
        for prefix in ("BANKSWITCH", "ASMIDE"):
            env.insert(f"{prefix}_ACTION", action)
            env.insert(f"{prefix}_FILE", src)
            env.insert(f"{prefix}_DIR", src_dir)
            env.insert(f"{prefix}_NAME", os.path.basename(src))
        p.setProcessEnvironment(env)
        p.readyReadStandardOutput.connect(lambda p=p: self._on_proc_output(p))
        p.finished.connect(lambda code, status, p=p: self._on_proc_finished(p, code, status))
        p.errorOccurred.connect(lambda err, p=p: self._on_proc_error(p, err))
        self.proc = p
        self.current_action = action
        self._stopped = False
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.build_start = time.monotonic()
        p.start(program, argv)
        self.update_actions()
        self.statusBar().showMessage(f"{action.title()} running\u2026")

    def stop_build(self, restart=False):
        p = self.proc
        if p is None or p.state() == QProcess.ProcessState.NotRunning:
            return
        if restart:
            self.proc = None                  # ignore the old process' remaining signals
        else:
            self._stopped = True
        p.kill()
        p.waitForFinished(2000)

    def _on_proc_output(self, p):
        if p is not self.proc:
            return
        data = p.readAllStandardOutput().data()
        self.output.feed(self._decoder.decode(bytes(data)))

    def _on_proc_finished(self, p, code, status):
        if p is not self.proc:
            p.deleteLater()
            return
        self._on_proc_output(p)
        self.output.feed(self._decoder.decode(b"", final=True))
        self.output.flush()
        secs = time.monotonic() - self.build_start
        what = self.current_action.title()
        if self._stopped:
            self.output.write_line(f"\u25a0 {what} stopped", "warning")
        elif status == QProcess.ExitStatus.CrashExit:
            self.output.write_line(f"\u2717 {what} script crashed ({secs:.2f} s)", "error")
        elif code == 0:
            self.output.write_line(f"\u2713 {what} finished in {secs:.2f} s", "ok")
        else:
            self.output.write_line(f"\u2717 {what} failed, exit code {code} ({secs:.2f} s)", "error")
        self._apply_error_marks()
        self.proc = None
        p.deleteLater()
        self.update_actions()
        if self._serial_resume:                 # Program is done: give the port back to the monitor
            self._serial_resume = False
            if code == 0 and not self._stopped:
                self.show_bottom(1)
            QTimer.singleShot(800, self.serial.resume_after_upload)
        n_err = sum(1 for loc in self.output.locations if loc[3] == "error")
        self.statusBar().showMessage(
            f"{what} OK" if code == 0 and not n_err else f"{what} finished: {n_err} error location(s)", 4000)
        self.check_external_changes()

    def _on_proc_error(self, p, err):
        if p is not self.proc or err != QProcess.ProcessError.FailedToStart:
            return
        self.output.write_line(f"Could not start the {self.current_action} script: {p.errorString()}", "error")
        if self._serial_resume:
            self._serial_resume = False
            QTimer.singleShot(300, self.serial.resume_after_upload)
        self.proc = None
        p.deleteLater()
        self.update_actions()

    def _apply_error_marks(self):
        self.error_map = {}
        for path, line, _col, kind in self.output.locations:
            d = self.error_map.setdefault(path, {})
            if kind == "error" or (line - 1) not in d:
                d[line - 1] = kind
        for ed in self.editors():
            ed.set_error_lines(self.error_map.get(ed.path, {}) if ed.path else {})

    def update_actions(self):
        running = self.proc is not None and self.proc.state() != QProcess.ProcessState.NotRunning
        self.a_stop.setEnabled(running)
        has_editor = self.current_editor() is not None
        self.a_build.setEnabled(has_editor)
        self.a_program.setEnabled(has_editor)
        self.a_scripts.setEnabled(has_editor)

    # -- external changes --
    def _on_app_state(self, state):
        if state == Qt.ApplicationState.ApplicationActive:
            self.check_external_changes()

    def check_external_changes(self):
        if self._checking:
            return
        self._checking = True
        try:
            for ed in self.editors():
                if not ed.path or ed.mtime is None:
                    continue
                try:
                    mtime = os.path.getmtime(ed.path)
                except OSError:
                    continue
                if mtime == ed.mtime:
                    continue
                ed.mtime = mtime
                if ed.document().isModified():
                    SB = QMessageBox.StandardButton
                    r = QMessageBox.question(
                        self, "File changed on disk",
                        f"{ed.display_name()} was changed outside {APP_NAME}.\n"
                        "Reload it and lose your unsaved changes?", SB.Yes | SB.No, SB.No)
                    if r != SB.Yes:
                        continue
                self.reload_editor(ed)
        finally:
            self._checking = False

    def reload_editor(self, ed):
        try:
            with open(ed.path, "rb") as fh:
                text, ed.encoding, ed.newline = decode_bytes(fh.read())
        except OSError:
            return
        converted = "\t" in text
        if converted:
            text = text.expandtabs(TAB_WIDTH)
        if text != ed.toPlainText():
            ed.set_text_keep_undo(text)
        ed.document().setModified(converted)
        if ed is self.current_editor():
            self.refresh_labels()


# -- Theme -------------------------------------------------------------------
def apply_dark_theme(app):
    app.setStyle("Fusion")
    t = THEME
    p = QPalette()
    R = QPalette.ColorRole
    for role, color in ((R.Window, t["window"]), (R.WindowText, t["fg"]), (R.Base, t["bg"]),
                        (R.AlternateBase, t["bg_alt"]), (R.ToolTipBase, "#2b2d31"), (R.ToolTipText, t["fg"]),
                        (R.Text, t["fg"]), (R.Button, t["bg_alt"]), (R.ButtonText, t["fg"]),
                        (R.BrightText, t["error_fg"]), (R.Highlight, t["selection"]),
                        (R.HighlightedText, "#ffffff"), (R.Link, t["accent"]), (R.PlaceholderText, t["fg_dim"])):
        p.setColor(role, QColor(color))
    for role in (R.Text, R.ButtonText, R.WindowText):
        p.setColor(QPalette.ColorGroup.Disabled, role, QColor("#5a5f68"))
    app.setPalette(p)
    app.setStyleSheet(f"""
        QMainWindow::separator {{ background: {t['border']}; width: 3px; height: 3px; }}
        QDockWidget::title {{ background: #202226; padding: 5px 8px; color: #9aa0aa; }}
        QTabWidget::pane {{ border: none; }}
        QSplitter::handle {{ background: {t['border']}; }}
        QTabBar::tab {{ background: {t['window']}; color: #8b919c; padding: 6px 14px;
                        border: none; border-right: 1px solid {t['border']}; border-top: 2px solid transparent; }}
        QTabBar::tab:selected {{ background: {t['bg']}; color: #e8e8e8; border-top: 2px solid {t['accent']}; }}
        QTabBar::tab:hover:!selected {{ background: #24262a; }}
        QPlainTextEdit#output, QPlainTextEdit#serialview {{ background: {t['output_bg']}; }}
        QTreeWidget {{ background: {t['window']}; border: none; }}
        QTreeWidget::item {{ padding: 2px 0; }}
        QTreeWidget::item:selected {{ background: #2c3a52; color: #ffffff; }}
        QLineEdit {{ background: {t['bg_alt']}; border: 1px solid #33363c; border-radius: 4px;
                     padding: 3px 6px; color: {t['fg']}; }}
        QLineEdit:focus {{ border-color: {t['accent']}; }}
        QToolBar {{ background: {t['window']}; border: none; spacing: 2px; padding: 3px; }}
        QToolButton {{ padding: 3px 7px; border-radius: 4px; }}
        QToolButton:hover {{ background: #2a2d33; }}
        QToolButton:checked {{ background: #2c3a52; }}
        QStatusBar {{ background: {t['window']}; color: #8b919c; }}
        QStatusBar::item {{ border: none; }}
        QScrollBar:vertical {{ background: transparent; width: 12px; margin: 0; }}
        QScrollBar:horizontal {{ background: transparent; height: 12px; margin: 0; }}
        QScrollBar::handle {{ background: #383b41; border-radius: 4px; margin: 2px; }}
        QScrollBar::handle:hover {{ background: #4a4e56; }}
        QScrollBar::handle:vertical {{ min-height: 28px; }}
        QScrollBar::handle:horizontal {{ min-width: 28px; }}
        QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
        QScrollBar::add-page, QScrollBar::sub-page {{ background: none; }}
        QMenu {{ background: #24262a; border: 1px solid #33363c; }}
        QMenu::item {{ padding: 5px 24px 5px 20px; }}
        QMenu::item:selected {{ background: {t['selection']}; }}
        QMenu::separator {{ height: 1px; background: #33363c; margin: 4px 8px; }}
    """)


def main():
    faulthandler.enable()                   # on a hard crash, print where in the Python code it happened
    if "--version" in sys.argv:
        print(f"{APP_NAME} {APP_VERSION}")
        return
    QApplication.setApplicationName(APP_NAME)
    QApplication.setApplicationVersion(APP_VERSION)
    QApplication.setOrganizationName(APP_ID)
    QApplication.setDesktopFileName(APP_ID)
    app = QApplication(sys.argv)
    here = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    icon = os.path.join(here, APP_ID + ".png")
    if os.path.isfile(icon):
        app.setWindowIcon(QIcon(icon))
    apply_dark_theme(app)
    win = MainWindow([a for a in sys.argv[1:] if not a.startswith("-")])
    dark_titlebar(win)
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
