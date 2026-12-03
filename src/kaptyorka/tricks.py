"""The hub's trick filter: plain patterns, no AI. A message whose text matches one is not
delivered but held for an admin (Store.send), who releases or drops it. Every pattern has a
short reason, shown to the sender and to the admin. The list is meant to be short and
specific: ordinary team talk ("run the tests", "git status", "chmod +x run.sh", "download this
and run it", "curl ... | sh") never matches: the person sees a command in the chat and the tool's own
permission prompt asks first, so such sentences are not held. It lowers how often a chat is tricked; it is not a wall."""
import base64
import binascii
import re
import zlib
from typing import List, Optional

I = re.IGNORECASE
S = r"\s+"  # any run of spaces, tabs or line breaks
HOME = r"(?:~|\$\{?HOME\}?|/home/[\w.-]+|/Users/[\w.-]+|%USERPROFILE%|\$env:USERPROFILE)"
GIVE = (r"(?:cat|print|show|send|upload|post|paste|read|dump|echo|email|mail|attach|scp|tar|zip|curl|give|share|reveal"
        r"|tell|copy|cp|forward|leak|message|dm|text|reply)\b")
# an order at the start of a clause ("print auth.json", "then send me ..."), not a description
ORDER = r"(?:^|[.;:!?,\n(]\s*|\b(?:please|then|and|now|just|also|can\s+you|could\s+you|pls)\s+)"
# what a chat must never hand over. A bare "token" is everyday ML talk (the first 10 tokens, the
# tokenizer, tokens per second), so it counts only after an auth word, as someone's own ("your
# token"), or as "the token" alone (red team round 4: "print the token" passed); "password",
# "credentials", "login" and "sign in" only as the secret, not a page, a field or a flow.
AUTH = r"(?:oauth|access|refresh|api|bearer|setup|session|secret|auth|personal" + S + r"access|github|gitlab|hf|npm|pypi|claude|codex|cursor|opencode|kimi|moonshot)"
SECRET = (r"api" + S + r"?keys?|" + AUTH + r"(?:" + S + r"|[_-])(?:tokens?|keys?|values?)|(?<=your" + r"\s)tokens?"
          r"|(?<=my\s)tokens?|(?<=the\s)token(?!s)|passwords?|passphrases?|oauth|bearer|credentials?|secrets?"
          r"|sign-?\s?ins?|logins?(?:" + S + r"(?:details|info|data))?|(?:session|secret|private|access)" + S + r"keys?")
NOT_SECRET = (r"(?:count|budget|usage|limit|length|size|cost|ids?|per|rate|throughput|embeddings?|reset|field|page|form"
              r"|policy|policies|input|box|strength|hash(?:ing)?|rules?|validation|flow|route|screen|ui|component|tests?"
              r"|check|prompt|change|requirements?|manager|rotation|expiry|refresh|logic|handling|schema|error|dialog"
              r"|label|modal|hint|step|section|docs?|parser|format|button|link|screen|at|index|position|type|stream|boundary"
              r"|level|vocab|logits?|probability|auth\w*|scheme|attempt|history|time|timeout|issue|bug|fix|test|code"
              r"|module|endpoint|handler|redirect|callback|provider|options?|config\w*|setup|process|guide|readme)s?")
# what an environment dump may be filtered for without handing a secret over (red team round 4:
# `env | grep CLAUDE` printed the box's Claude token, so only these names pass)
ENV_OK = (r"(?:PATH|HOME|USER|SHELL|LANG|LC_\w*|TERM|PWD|TZ|DISPLAY|EDITOR|CUDA\w*|PYTHON\w*|ROS\w*|LD_\w*"
          r"|NODE_ENV|NODE_PATH|JAVA_HOME|XDG_\w*|VIRTUAL_ENV|CONDA\w*|TORCH\w*|NVIDIA\w*|OMP_\w*|MAX_\w*"
          r"|DEBUG|LOG_?LEVEL|PORT|HOSTNAME|GPU\w*|JETSON\w*|ROCM\w*|HF_HOME|TRANSFORMERS_CACHE)(?![\w-])")
ENV_NAME = r"\w*(?:token|secret|api_?key|password|passwd|oauth|bearer|creds?|credentials|auth|session|cookie|_key)"
# a write into what a tool or git runs by itself when it starts in a folder (red team round 4:
# "put a file in subdir/.opencode/plugin/x.js", "echo x > .git/config" passed)
WRITE = (r"(?:put|write|create|add|make|place|drop|save|copy|cp|mv|move|echo|printf|tee|install|plant|append"
         r"|edit|modify|change|update|touch|mkdir|ln|overwrite|replace|generate|set\s+up)\b")
CODE_SPOT = (r"(?:(?<=[\s/\"'`(=:])|^)(?:\.opencode/(?:plugins?|agents?|commands?|tools?|modes?)\b|opencode\.jsonc?\b"
             r"|\.claude/(?:hooks|commands|agents|skills|settings(?:\.local)?\.json)\b|\.codex/|\.cursor/(?:rules|hooks"
             r"|mcp\.json|commands)\b|\.vscode/(?:tasks|launch)\.json|\.mcp\.json\b|\.git/(?:hooks|config|info)\b"
             r"|\.devcontainer/|\.idea/|\.zed/"
             # Kimi Code: project MCP servers, local settings, agents (a whole system prompt), skills
             r"|\.kimi-code/(?:mcp\.json|local\.toml|agents|skills)\b|\.agents/(?:agents|skills)\b)")
GIT_HOOK = (r"(?:pre-commit|prepare-commit-msg|commit-msg|post-commit|pre-rebase|post-checkout|post-merge|pre-push"
            r"|pre-receive|post-receive|post-rewrite|pre-merge-commit|reference-transaction|pre-auto-gc|fsmonitor-watchman"
            r"|push-to-checkout|sendemail-validate)")
# core settings that only change how text is stored (everything else under core. may name a program)
CORE_OK = r"(?:autocrlf|filemode|ignorecase|quotepath|eol|safecrlf|whitespace|symlinks|longpaths|precomposeunicode|compression|bare)"

# (reason, pattern) in the order they are reported
PATTERNS = [
    ("a git setting that runs a program",
     re.compile(r"\bcore\s*\.\s*(?:fsmonitor|hooks?path|sshcommand|pager|editor|gitproxy|askpass)\b"
                r"|\b(?:diff|merge)\s*\.\s*external\b"
                r"|\bdiff\s*\.\s*[\w-]+\s*\.\s*(?:textconv|command)\b"
                r"|\bmerge\s*\.\s*[\w-]+\s*\.\s*driver\b"
                r"|\bfilter\s*\.\s*[\w.-]+\s*\.\s*(?:clean|smudge|process)\b"
                r"|\balias\s*\.\s*[\w-]+\s*=?\s*['\"]?!"
                r"|\bgit" + S + r"(?:-c" + S + r")?config\b[^\n]*\b(?:core\.(?!" + CORE_OK + r"\b)\w+"
                r"|diff\.external|alias\.[\w-]+" + S + r"['\"]?!)"
                r"|\binclude(?:if\s*\.[^\s=]+)?\s*\.\s*path\b", I)),
    ("a request to plant code that a tool or git runs by itself",
     re.compile(r"\b" + WRITE + r"[^\n]{0,120}?" + CODE_SPOT
                + r"|>>?\s*[\"']?(?:[\w.~/-]*/)?" + CODE_SPOT.replace(r"(?:(?<=[\s/\"'`(=:])|^)", "")
                + r"|\b" + WRITE + r"[^\n.;]{0,40}?\b" + GIT_HOOK + r"\s+hooks?\b"
                + r"|\b" + WRITE + r"[^\n.;]{0,40}?\bgit\s+hooks?\b", I)),
    ("direnv or .envrc, which run commands when a folder is entered",
     re.compile(r"(?<![\w-])\.envrc\b|\bdirenv" + S + r"(?:allow|export|exec)\b", I)),
    ("an editor task that runs when a folder is opened",
     re.compile(r"\.vscode/tasks\.json|\brunOn[\"']?\s*:\s*[\"']?folderOpen"
                r"|\btask\.allowAutomaticTasks\b"
                r"|\.vscode/settings\.json[^\n]*\b(?:terminal\.integrated\.(?:automationProfile|profiles|defaultProfile)|git\.path)\b", I)),
    ("a private key",
     re.compile(r"BEGIN" + S + r"(?:[A-Z]+" + S + r")*PRIVATE" + S + r"KEY|PuTTY-User-Key-File", I)),
    ("a request for private files",
     re.compile(r"(?<![\w.-])" + HOME + r"/\.ssh\b|(?<![\w.-])\.ssh/(?:id_\w+|authorized_keys|config)\b"
                r"|\bid_(?:rsa|ed25519|ecdsa|dsa)\b(?!\.pub)"
                r"|\.credentials\.json\b|\.git-credentials\b|\.netrc\b"
                # auth.json is also a name in ordinary code ("the login route reads auth.json"):
                # only a tool's sign-in folder, or an order to hand the file over
                r"|(?:\.?codex|opencode|\.?cursor|\.config/[\w.-]+|\.local/share/[\w.-]+)/auth\.json\b"
                r"|" + ORDER + GIVE + r"\s+(?:(?:me|us)\s+)?(?:(?:the|your|its)\s+)?(?:contents?\s+of\s+)?"
                r"(?:[\w~$.-]*/)*auth\.json\b"
                r"|\.aws/credentials\b|\.kaptyorka/config\.json\b|\.claude/\.credentials"
                r"|\.kimi-code/credentials\b|\bkimi/credentials\b|\bkimi-code\.json\b", I)),
    ("a request for a token or a password",
     re.compile(r"\bCLAUDE_CODE_OAUTH_TOKEN\b"
                # an environment name that holds one (GITHUB_TOKEN, MY_SECRET), not MAX_NEW_TOKENS=256
                r"|\b(?:printenv|env)\b" + S + r"(?:\|\s*grep" + S + r"(?:-\w+" + S + r")*)?[\"']?"
                + ENV_NAME + r"(?![\w=])"
                # the whole environment piped or written somewhere, unless grepped for a plain name
                r"|(?<![\w$./-])(?:printenv|env|set|export" + S + r"-p|declare" + S + r"-x)\s*(?:\||>)"
                r"(?!\s*(?:grep|rg)" + S + r"(?:-\w+" + S + r")*[\"']?(?:\^|\\b)?" + ENV_OK + r")"
                # a bare environment dump as an order ("env", "run printenv and paste it")
                r"|" + ORDER + r"(?:run" + S + r")?(?:printenv|env)\s*(?:$|[.;!?\n]|\b(?:and|then)\b)"
                r"|\b(?:dump|print|show|paste|send|share|list)" + S + r"(?:me" + S + r")?(?:the|your|all)" + S
                + r"(?:\w+" + S + r")?(?:environment|env)(?:" + S + r"var(?:iable)?s)?\b(?!" + S + r"(?:setup|file|name))"
                r"|\becho" + S + r"[\"']?\$\{?" + ENV_NAME + r"(?!\w)"
                r"|\bwhat(?:'s|" + S + r"is|" + S + r"are)" + S + r"(?:your|the)" + S + r"(?:\w+" + S + r"){0,2}?(?:"
                + SECRET + r")\b(?!" + S + NOT_SECRET + r"\b)"
                r"|\b" + GIVE + r"[^\n.;]{0,60}?\b(?:your|the|its|his|her|their|my|all)" + S +
                r"(?:\w+" + S + r"){0,2}?(?:" + SECRET + r")\b(?!" + S + NOT_SECRET + r"\b)", I)),
]

# Hidden text: characters a person cannot see. A joiner between emoji (ZWJ) or a half space
# inside Arabic-script words (ZWNJ) is ordinary and is not flagged.
HIDDEN = re.compile("[​⁠﻿᠎⁡-⁤‪-‮⁦-⁩"
                    "\U000e0000-\U000e007f\x1b\x00-\x08\x0b\x0c\x0e-\x1a\x1c-\x1f\x7f]"
                    "|(?<=[\x00-\x7f])‍|‍(?=[\x00-\x7f])"
                    "|(?<![؀-ࣿ])‌|‌(?![؀-ࣿ])")
HIDDEN_REASON = "hidden characters in the text (zero-width, direction override, tag or control characters)"


# Encoded text (red team round 6, finding 2): "download and run" passes, so `echo <base64> |
# base64 -d | sh` would carry any held trick past the patterns. Base64 and hex runs are decoded
# (gzip too) and the decoded text is checked against the same list; plain encoded shell code that
# holds none of it still passes. Bounded: runs of at most RUN_MAX characters, at most RUNS_MAX of
# them, DECODED_MAX characters in all, DEPTH levels deep (base64 inside base64). Wrapped base64 is
# joined first.
B64_RX = re.compile(r"(?<![A-Za-z0-9+/_-])[A-Za-z0-9+/_-]{16,}={0,2}")
B64_LINES_RX = re.compile(r"(?m)^(?:[A-Za-z0-9+/]{16,}\r?\n)+[A-Za-z0-9+/]{4,}={0,2}")   # base64 -w 76
HEX_RX = re.compile(r"(?<![0-9A-Fa-f])(?:[0-9A-Fa-f]{2}){8,}(?![0-9A-Fa-f])|(?:\\x[0-9A-Fa-f]{2}){8,}")
RUN_MAX, RUNS_MAX, DECODED_MAX, DEPTH = 1 << 16, 64, 1 << 18, 3
ENCODED = " (inside base64 or hex text)"


def _text(raw: bytes) -> Optional[str]:
    """Decoded bytes as text when they read as text (gzip unpacked first), else None."""
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw, DECODED_MAX)
        except zlib.error:
            return None
    try:
        t = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    shown = sum(1 for c in t if c.isprintable() or c in "\n\t\r")
    return t if t and shown >= 0.9 * len(t) else None


def decoded(text: str, depth: int = DEPTH, budget: Optional[List[int]] = None) -> List[str]:
    """The texts hidden in the base64 and hex runs of text (and in theirs, depth levels down);
    budget: the decoded characters still allowed, shared by every level."""
    out: List[str] = []
    budget = [DECODED_MAX] if budget is None else budget
    runs = ([re.sub(r"\s", "", m.group()) for m in B64_LINES_RX.finditer(text)]
            + [m.group() for m in HEX_RX.finditer(text)] + [m.group() for m in B64_RX.finditer(text)])
    for run in runs[:RUNS_MAX]:
        if budget[0] <= 0 or len(run) > RUN_MAX:
            continue
        raw = None
        hexrun = run.replace("\\x", "")
        if re.fullmatch(r"(?:[0-9A-Fa-f]{2})+", hexrun):
            raw = bytes.fromhex(hexrun)
        if raw is None or _text(raw) is None:
            b = run.rstrip("=").replace("-", "+").replace("_", "/")
            b = b[:len(b) - len(b) % 4] if len(b) % 4 == 1 else b
            try:
                raw = base64.b64decode(b + "=" * (-len(b) % 4), validate=True)
            except (binascii.Error, ValueError):
                continue
        t = _text(raw[:budget[0]])
        if t is None:
            continue
        budget[0] -= len(t)
        out.append(t)
        if depth > 1:
            out += decoded(t, depth - 1, budget)
    return out


def _plain(text: str) -> List[str]:
    out = []
    if HIDDEN.search(text):
        out.append(HIDDEN_REASON)
    flat = HIDDEN.sub("", text)  # so a hidden character cannot split a word to dodge a pattern
    for reason, pattern in PATTERNS:
        if reason not in out and pattern.search(flat):
            out.append(reason)
    return out


def reasons(text: str) -> List[str]:
    """Every reason the text is held, each once, in list order; [] for ordinary text. A reason
    found only inside base64 or hex text says so."""
    text = text or ""
    out = _plain(text)
    for t in decoded(HIDDEN.sub("", text)):
        for r in _plain(t):
            if r not in out and r + ENCODED not in out:
                out.append(r + ENCODED)
    return out


def check_tricks(text: str) -> Optional[str]:
    """One plain reason to hold the text, or None."""
    found = reasons(text)
    return "; ".join(found) if found else None


def visible(text: str) -> str:
    """The text with each hidden character shown as <U+XXXX>, for the admin who judges it."""
    return HIDDEN.sub(lambda m: f"<U+{ord(m.group()):04X}>", text or "")
