#!/usr/bin/env python3
"""Index and search entry-point classes (HTTP / Feign / XXL-Job / @Scheduled / MQ listeners).

Usage (run inside the repo or any of its worktrees):
    find_class.py KEYWORD [KEYWORD ...]   all keywords must match; each keyword is a
                                          case-insensitive regex, e.g. 'wx|微信|wechat' 'notify|callback|回调'
    find_class.py --rebuild               force re-index
    find_class.py --stats                 show index info

The index lives in ../cache/<worktree>.tsv and is rebuilt automatically when
HEAD or the set of modified/untracked .java files changes.
"""
import argparse
import hashlib
import re
import subprocess
import sys
from pathlib import Path

CACHE_DIR = Path.home() / ".cache" / "find-class"

CANDIDATE_GREP = "@(RestController|Controller|FeignClient|XxlJob|Scheduled|RabbitListener|KafkaListener)"

MAPPING_VERB = {
    "RequestMapping": "ANY", "GetMapping": "GET", "PostMapping": "POST",
    "PutMapping": "PUT", "DeleteMapping": "DELETE", "PatchMapping": "PATCH",
}
ENTRY_ANNS = set(MAPPING_VERB) | {"XxlJob", "Scheduled", "RabbitListener", "KafkaListener"}

NOISE_RE = re.compile(r"[^\n]")
LEXICAL_RE = re.compile(
    r'//[^\n]*|/\*.*?\*/|"""(.*?)"""|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'', re.S)
PAREN_RE = re.compile(r"[()]")
ANN_RE = re.compile(r"@\s*([A-Za-z_][\w.]*)")
CLASS_RE = re.compile(r"\b(class|interface|enum)\s+(\w+)")
JAVADOC_RE = re.compile(r"/\*\*(.*?)\*/", re.S)


def blank(s):
    return NOISE_RE.sub(" ", s)


def mask_lexical(src):
    """Blank comments and string/char contents, keeping length and newlines."""
    def repl(m):
        s = m.group()
        if s.startswith("//") or s.startswith("/*"):
            return blank(s)
        if s.startswith('"""'):
            return '"""' + blank(s[3:-3]) + '"""'
        return s[0] + blank(s[1:-1]) + s[-1]
    return LEXICAL_RE.sub(repl, src)


def mask_parens(code):
    """Blank everything inside outermost parentheses, so braces/semicolons that are left are structural."""
    out, last, depth, start = [], 0, 0, 0
    for m in PAREN_RE.finditer(code):
        if m.group() == "(":
            if depth == 0:
                start = m.start()
            depth += 1
        elif depth > 0:
            depth -= 1
            if depth == 0:
                out.append(code[last:start + 1])
                out.append(blank(code[start + 1:m.start()]))
                last = m.start()
    out.append(code[last:])
    return "".join(out)


def annotations(struct, text, lo, hi):
    """[(name, raw_args, start, end)] for annotations in struct[lo:hi]."""
    res = []
    for m in ANN_RE.finditer(struct, lo, hi):
        name = m.group(1).split(".")[-1]
        if name == "interface":
            continue
        k = m.end()
        while k < hi and struct[k] in " \t\r\n":
            k += 1
        args, end = "", m.end()
        if k < hi and struct[k] == "(":
            c = struct.find(")", k)
            if c < 0:
                continue
            args, end = text[k + 1:c], c + 1
        res.append((name, args, m.start(), end))
    return res


def boundary(struct, pos):
    return max(struct.rfind(c, 0, pos) for c in ";{}") + 1


def split_top(s, sep=","):
    """Split on sep at nesting depth 0, ignoring separators inside quotes."""
    parts, depth, cur, quote, i = [], 0, [], None, 0
    while i < len(s):
        ch = s[i]
        if quote:
            cur.append(ch)
            if ch == "\\" and i + 1 < len(s):
                cur.append(s[i + 1])
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            cur.append(ch)
        elif ch in "({[":
            depth += 1
            cur.append(ch)
        elif ch in ")}]":
            depth -= 1
            cur.append(ch)
        elif ch == sep and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def attr(args, names):
    """Values of the first matching attribute as a list of strings.
    A bare positional argument counts as 'value'. String literals are unquoted; other expressions stay raw."""
    if not args.strip():
        return []
    for part in split_top(args):
        m = re.match(r"(\w+)\s*=\s*(.*)$", part, re.S)
        key, val = (m.group(1), m.group(2).strip()) if m else ("value", part)
        if key not in names:
            continue
        if val.startswith("{") and val.endswith("}"):
            items = split_top(val[1:-1])
        else:
            items = [val]
        return [unquote(i) for i in items if i]
    return []


def unquote(expr):
    pieces = re.findall(r'"((?:\\.|[^"\\])*)"', expr)
    only_strings = re.fullmatch(r'\s*"(?:\\.|[^"\\])*"(\s*\+\s*"(?:\\.|[^"\\])*")*\s*', expr)
    if only_strings:
        return "".join(pieces)
    return re.sub(r"\s+", " ", expr).strip()


def javadoc_desc(block):
    ms = JAVADOC_RE.findall(block)
    if not ms:
        return ""
    for line in ms[-1].splitlines():
        t = re.sub(r"^\s*\*+\s?", "", line)
        t = re.sub(r"<[^>]+>", "", t).strip()
        if not t or re.match(r"(?i)created\b", t):
            continue
        if t.startswith("@"):
            return ""
        return t[:80]
    return ""


def swagger_desc(anns, kind):
    for name, args, _, _ in anns:
        if kind == "class":
            if name == "Api":
                v = attr(args, {"tags", "value"})
                if v:
                    return "/".join(v)[:80]
            if name == "Tag":
                v = attr(args, {"name"}) + attr(args, {"description"})
                if v:
                    return " ".join(v)[:80]
        else:
            if name == "ApiOperation":
                v = attr(args, {"value"})
                if v and v[0]:
                    return v[0][:80]
            if name == "Operation":
                v = attr(args, {"summary"})
                if v and v[0]:
                    return v[0][:80]
    return ""


def join_route(prefix, p):
    if not p:
        r = prefix or "/"
    else:
        r = (prefix.rstrip("/") + "/" + p.lstrip("/")) if prefix else p
    # add the leading slash only to plain paths; a bare constant like Foo.BASE_PATH stays as written
    return "/" + r if re.match(r"[\w{-]+(/|$)", r) and not re.match(r"[A-Za-z_]\w*\.", r) else r


def parse_file(text, rel, module):
    code = mask_lexical(text)
    struct = mask_parens(code)
    cm = CLASS_RE.search(struct)
    if not cm:
        return []
    cname, cstart = cm.group(2), cm.start()
    cs = boundary(struct, cstart)
    canns = annotations(struct, text, cs, cstart)
    cnames = {a[0] for a in canns}
    cdesc = swagger_desc(canns, "class") or javadoc_desc(text[cs:cstart])

    feign = "FeignClient" in cnames
    prefixes = [""]
    for name, args, _, _ in canns:
        if name == "RequestMapping":
            prefixes = attr(args, {"value", "path"}) or [""]
    if feign:
        for name, args, _, _ in canns:
            if name == "FeignClient":
                svc = attr(args, {"name", "value"})
                fpath = attr(args, {"path"})
                if svc:
                    cdesc = (cdesc + f" [feign:{svc[0]}]").strip()
                if fpath:
                    prefixes = [join_route(fpath[0], p) if p else fpath[0] for p in prefixes]

    def line_of(pos):
        return text.count("\n", 0, pos) + 1

    def rec(kind, verb, route, method, mdesc, pos):
        return (kind, cname, cdesc, verb, route, method, mdesc, module, f"{rel}:{line_of(pos)}")

    records = []
    # class-level MQ listeners
    for name, args, start, _ in canns:
        if name in ("RabbitListener", "KafkaListener"):
            key = {"queues", "id"} if name == "RabbitListener" else {"topics"}
            routes = attr(args, key) or ["?"]
            records.append(rec("MQ-" + name[:-8].upper(), "", ",".join(routes), "", "", start))

    for name, args, start, end in annotations(struct, text, cstart, len(struct)):
        if name not in ENTRY_ANNS:
            continue
        bs = boundary(struct, start)
        stops = [i for i in (struct.find("{", end), struct.find(";", end)) if i >= 0]
        be = min(stops) if stops else len(struct)
        banns = annotations(struct, text, bs, be)
        mm = None
        for m in re.finditer(r"(\w+)\s*\(", struct[bs:be]):
            before = struct[bs + m.start() - 1] if m.start() > 0 else ""
            if before not in "@.":
                mm = m
                break
        method = mm.group(1) if mm else ""
        mpos = bs + mm.start() if mm else start
        mdesc = swagger_desc(banns, "method") or javadoc_desc(text[bs:be])

        if name in MAPPING_VERB:
            verb = MAPPING_VERB[name]
            if name == "RequestMapping":
                ms = re.findall(r"RequestMethod\.(\w+)", " ".join(attr(args, {"method"})))
                verb = "|".join(ms) if ms else "ANY"
            paths = attr(args, {"value", "path"}) or [""]
            routes = [join_route(pre, p) for pre in prefixes for p in paths][:6]
            records.append(rec("FEIGN" if feign else "HTTP", verb, " ".join(routes), method, mdesc, mpos))
        elif name == "XxlJob":
            records.append(rec("JOB", "", ",".join(attr(args, {"value"})), method, mdesc, mpos))
        elif name == "Scheduled":
            records.append(rec("SCHED", "", re.sub(r"\s+", " ", args).strip(), method, mdesc, mpos))
        else:
            key = {"queues", "id"} if name == "RabbitListener" else {"topics"}
            routes = attr(args, key) or ["?"]
            records.append(rec("MQ-" + name[:-8].upper(), "", ",".join(routes), method, mdesc, mpos))
    return records


def git(root, *args):
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    return r.stdout


def fingerprint(root):
    head = git(root, "rev-parse", "HEAD").strip() or "nohead"
    dirty = git(root, "status", "--porcelain", "-uall", "--", "*.java")
    # status text is unchanged when an already-modified file is edited again, so add mtime+size
    stamp = [dirty]
    for line in dirty.splitlines():
        p = root / line[3:].split(" -> ")[-1].strip().strip('"')
        try:
            st = p.stat()
            stamp.append(f"{p}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            stamp.append(f"{p}:gone")
    return head[:12] + ":" + hashlib.sha1("\n".join(stamp).encode()).hexdigest()[:8]


def cache_file(root):
    key = f"{root.name}-{hashlib.sha1(str(root).encode()).hexdigest()[:6]}"
    return CACHE_DIR / f"{key}.tsv"


def clean(s):
    return re.sub(r"[\t\r\n]+", " ", s).strip()


def build(root, fp):
    files = git(root, "grep", "--untracked", "-l", "-E", CANDIDATE_GREP, "--", "*.java").splitlines()
    rows = []
    for rel in sorted(f for f in files if "/src/main/" in f):
        try:
            text = (root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        module = rel.split("/src/main/")[0]
        try:
            rows.extend(parse_file(text, rel, module))
        except Exception as e:  # keep indexing the rest; report the file
            print(f"warn: failed to parse {rel}: {e!r}", file=sys.stderr)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    out = cache_file(root)
    with out.open("w", encoding="utf-8") as f:
        f.write(f"# root={root}\n# fingerprint={fp}\n")
        f.write("# kind\tclass\tclass_desc\tverb\troute\tmethod\tmethod_desc\tmodule\tfile:line\n")
        for r in rows:
            f.write("\t".join(clean(c) for c in r) + "\n")
    return rows


def load(root, rebuild):
    fp = fingerprint(root)
    cf = cache_file(root)
    if not rebuild and cf.exists():
        with cf.open(encoding="utf-8") as f:
            header = [next(f, "") for _ in range(2)]
        if f"# fingerprint={fp}" in header[1]:
            return read_rows(cf), False
    print(f"(indexing {root.name} ...)", file=sys.stderr)
    build(root, fp)
    return read_rows(cf), True


def read_rows(cf):
    rows = []
    with cf.open(encoding="utf-8") as f:
        for line in f:
            if line.startswith("#"):
                continue
            cols = line.rstrip("\n").split("\t")
            if len(cols) == 9:
                rows.append(cols)
    return rows


def search(rows, keywords, max_classes, per_class):
    pats = [re.compile(k, re.I) for k in keywords]
    groups = {}
    for r in rows:
        kind, cls, cdesc, verb, route, method, mdesc, module, loc = r
        hay = " ".join((cls, cdesc, verb, route, method, mdesc, loc))
        if not all(p.search(hay) for p in pats):
            continue
        focus = " ".join((cls, route, method, mdesc))
        score = sum(1 for p in pats if p.search(focus))
        g = groups.setdefault((cls, module, loc.rsplit(":", 1)[0]), {"score": 0, "cdesc": cdesc, "hits": []})
        g["score"] += 1 + score
        g["hits"].append((kind, verb, route, method, mdesc, loc))
    ranked = sorted(groups.items(), key=lambda kv: (-kv[1]["score"], kv[0][0]))
    return ranked[:max_classes], len(ranked)


def render(ranked, total):
    for (cls, module, path), g in ranked:
        desc = f"  {g['cdesc']}" if g["cdesc"] else ""
        print(f"{cls}{desc}\n  {path}")
        for kind, verb, route, method, mdesc, loc in g["hits"][:ARGS.per]:
            line = loc.rsplit(":", 1)[1]
            tag = f"{kind} {verb}".strip()
            d = f"  # {mdesc}" if mdesc else ""
            print(f"    :{line}  {tag} {route}  {method}(){d}")
        extra = len(g["hits"]) - ARGS.per
        if extra > 0:
            print(f"    ... +{extra} more in this class")
    if total > len(ranked):
        print(f"({total - len(ranked)} more classes not shown; add keywords or use -n)")


def main():
    global ARGS
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("keywords", nargs="*")
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("-n", type=int, default=10, help="max classes (default 10)")
    ap.add_argument("--per", type=int, default=6, help="max entries per class (default 6)")
    ARGS = ap.parse_args()

    top = git(Path.cwd(), "rev-parse", "--show-toplevel").strip()
    if not top:
        sys.exit("error: not inside a git repository")
    root = Path(top)
    rows, rebuilt = load(root, ARGS.rebuild)

    if ARGS.stats or not ARGS.keywords:
        kinds = {}
        for r in rows:
            kinds[r[0]] = kinds.get(r[0], 0) + 1
        print(f"root: {root}\nindex: {cache_file(root)}\nentries: {len(rows)} {kinds}")
        return
    ranked, total = search(rows, ARGS.keywords, ARGS.n, ARGS.per)
    if not ranked:
        print("no match; loosen keywords (fewer words, more synonyms with '|')")
        return
    render(ranked, total)


if __name__ == "__main__":
    main()
