/**
 * Shell-write detector for guard rule G5 (TypeScript port of `shell_write_targets` in
 * hooks/shoal_guard.py; both replay tests/fixtures/shell_write_cases.json).
 *
 * A literal reading of a shell command string, not a shell parser.  Counts `>`, `>>`, `>|`, `&>`
 * redirects to a word, `tee [-a] file...`, `sed -i` / `--in-place` and `perl -i` (`-pi`, `-0pi`, `-i.bak`), each at command position
 * (after `;`, `|`, `&&`, newline, `(`, `then`, `do`, or wrappers such as `sudo`, `env`, `xargs`,
 * `find -exec`).  Never counts: `>&2` / `2>&1` duplications, `<` input, here-document bodies,
 * quoted text, `[[ ]]`, `(( ))`, `$(( ))`, comments and `>(...)`.  Writes through any other interpreter or
 * command (node, `perl -e` code that opens a file, cp, mv, patch, git apply, dd, ...) are not detected.
 *
 * Python (`python[0-9.]*` at command position): when one runs, the whole command text is scanned with
 * PY_WRITE_RE (with `main`, M16, a name in a simple script bound only to string literals resolves to them; literal-mode `open(..., 'w|a|x')`, `.write_text(` / `.write_bytes(`, `shutil.copy*(` /
 * `shutil.move(`, `os.remove|unlink|rename|replace(`); `open('literal', ...)` reports that path, any other
 * hit UNKNOWN_TARGET, after the shell targets.  A guardrail, not a sandbox: exec/eval, getattr,
 * subprocess, script files, computed modes, `node -e`, cp and mv are not covered.
 *
 * Two literal rewrites (see the Python docstring): a standalone `NAME=<known path>` / `export NAME=...`
 * that runs unconditionally is substituted into a later target starting with `$NAME` / `${NAME}`; a
 * `cd <known path>` followed by `;`, `&&` or a newline, while every command so far was an assignment or a
 * `cd`, makes later relative targets (python `open('x')` too) absolute under it.
 */

/** Target reported when a write is certain but its file is not (see the Python module). */
export const UNKNOWN_TARGET = "$?";

const WORD_BREAK = " \t\r\n;|&<>()";
const ASSIGNMENT_RE = /^[A-Za-z_][A-Za-z0-9_]*=/;
const DOUBLE_BRACKET_END_RE = /(?:^|\s)\]\](?=$|[\s;&|)])/g;
const VAR_REF_RE = /^\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)\})(?=\/|$)/;
const KNOWN_BASE_RE = /^(?:\/|~(?=\/|$)|\$(?:HOME|TMPDIR|\{HOME\}|\{TMPDIR\})(?=\/|$))/;
const SET_COMMANDS = new Set(["export", "declare", "local", "typeset", "readonly"]);
const CD_NAMES = new Set(["cd", "pushd", "popd"]);
const COMMAND_KEEP = new Set(["then", "do", "else", "elif", "if", "while", "until", "!", "{"]);
const COMMAND_WRAPPERS = new Set(["sudo", "command", "exec", "env", "time", "nohup", "builtin", "xargs"]);
const FIND_EXEC = new Set(["-exec", "-execdir"]);
const PYTHON_NAME_RE = /^python[0-9.]*$/;
const PY_WRITE_RE = new RegExp(
  String.raw`\bopen\(\s*(?:(['"])([^'"\n]*)\1)?[^\n]{0,200}?,\s*(?:mode=)?['"][rbt]*[wax][rbt+]*['"]` +
    String.raw`|\.write_(?:text|bytes)\(` +
    String.raw`|\bshutil\.(?:copy\w*|move)\(` +
    String.raw`|\bos\.(?:remove|unlink|rename|replace)\(`,
  "g",
);

// main's reading (M16): the same writes, but a match never runs across a second `open(`, so none hides another.
const PY_MAIN_WRITE_RE = new RegExp(
  PY_WRITE_RE.source.replace(String.raw`(?:(['"])([^'"\n]*)\1)?[^\n]{0,200}?`, () => String.raw`(?:(?!\bopen\()[^\n]){0,200}?`),
  "g",
);
// A write whose target can be read off: the first argument of `open` is one literal or name, and no parenthesis
// separates it from the mode; `name.write_*(` / `Path(name).write_*(`.
const PY_OPEN_ARG_RE =
  /open\(\s*(?:(['"])([^'"\n]*)\1|([A-Za-z_]\w*))\s*,(?:[^()\n]{0,200}?,)?\s*(?:mode=)?['"][rbt]*[wax][rbt+]*['"]/y;
const PY_RECEIVER_RE =
  /(?:(?<![\w.])(?:pathlib\.)?Path\(\s*([A-Za-z_]\w*)\s*\)|(?<![\w.])([A-Za-z_]\w*))\.write_(?:text|bytes)\($/;
// A method `.open` whose first argument is a write mode (`Path(x).open('w')`): a write with no target to read.
const PY_METHOD_WRITE_RE = /\.open\(\s*(?:mode\s*=\s*)?['"][rwaxbt+]*[wax+][rwaxbt+]*['"]\s*[,)]/;
const PY_MASK_RE =
  /'''[\s\S]*?'''|"""[\s\S]*?"""|'(?:\\[\s\S]|[^'\\\n])*'|"(?:\\[\s\S]|[^"\\\n])*"|#[^\n]*/g;
const PY_FSTRING_PREFIX_RE = /(?<![A-Za-z0-9_])(?:[rR]?[fF]|[fF][rR])$/;
// The "simple script" whitelist (see pyMaskSimple).
const PY_UNSIMPLE_RE = new RegExp(
  String.raw`\b(?:def|lambda|class|exec|eval|globals|locals|vars|setattr|delattr|getattr|chdir|fchdir|subprocess|popen|system` +
    String.raw`|builtins|modules|importlib|_getframe|f_globals|f_locals)\b|\b__\w+__\b|\\[ \t\r]*\n` +
    String.raw`|\.(?:open|Path|read_text|write_text|write_bytes)\s*=(?!=)|[^\x00-\x7f]`,
);
const PY_MODULES = new Set([
  "collections", "csv", "datetime", "difflib", "fnmatch", "glob", "hashlib", "io", "itertools", "json", "math", "os",
  "pathlib", "re", "shutil", "string", "sys", "textwrap", "time", "tomllib", "yaml",
]);
const PY_IMPORT_RE = /(?:^|;)[ \t]*(?:from[ \t]+([\w.]+)[ \t]+import\b([^\n;]*)|import[ \t]+([^\n;]+))/gm;
const PY_COMPOUND_RE = /^(?:if|for|while|with|try|else|elif|except|finally|async|match|case)\b/;

/** A python program and whether the shell passes it through unexpanded. */
type PySource = [string, boolean];

/**
 * `source` with comments and string contents (not f-strings) blanked, when it is a simple script: one where a
 * name can only change by a statement that shows it.  null otherwise.
 */
function pyMaskSimple([source, literal]: PySource): string | null {
  if (!literal && (source.includes("$") || source.includes("`"))) return null;
  if (/\r(?!\n)|[\f\v]/.test(source)) return null;
  const masked = source.replace(PY_MASK_RE, (text: string, offset: number) =>
    text[0] !== "#" && PY_FSTRING_PREFIX_RE.test(source.slice(Math.max(0, offset - 3), offset))
      ? text
      : text.replace(/[^\n]/g, " "));
  if (PY_UNSIMPLE_RE.test(masked)) return null;
  const imports = [...masked.matchAll(PY_IMPORT_RE)];
  if (imports.length !== (masked.match(/\bimport\b/g) ?? []).length) return null;
  for (const m of imports) {
    const names = m[1] ? [m[1]] : m[3].split(",");
    if (names.some((n) => !PY_MODULES.has(n.trim().split(" ")[0].split(".")[0])) || (m[2] ?? "").includes("*")) return null;
  }
  // `open` / `Path` / `print` are only ever called, or `Path` imported from pathlib under its own name
  for (const m of masked.matchAll(/(?<![\w.])(?:open|Path|print)(?!\w)/g)) {
    const after = masked.slice(m.index + m[0].length);
    if (/^[ \t]*\(/.test(after)) continue;
    const line = masked.slice(masked.lastIndexOf("\n", m.index - 1) + 1, m.index);
    const imported = m[0] === "Path" && /\bfrom[ \t]+pathlib[ \t]+import\b[ \w,(]*$/.test(line) &&
      !/\bas[ \t]+$/.test(line) && !/^[ \t]+as\b/.test(after);
    if (!imported) return null;
  }
  for (const m of masked.matchAll(/\.[ \t]*open[ \t]*\(/g)) { // a method `open` must visibly only read
    const rest = source.slice(m.index + m[0].length);
    if (!/^\s*(?:['"]r[bt]*['"]\s*)?(?:,?\s*encoding\s*=\s*['"][\w-]+['"]\s*)?\)/.test(rest)) return null;
  }
  return masked;
}

/** `pos` starts a top-level statement: column 0, or after `;` on a plain line at column 0, outside every bracket. */
function pyTopLevel(masked: string, pos: number): boolean {
  const before = masked.slice(0, pos);
  if ((before.match(/[([{]/g)?.length ?? 0) !== (before.match(/[)\]}]/g)?.length ?? 0)) return false;
  const line = before.slice(before.lastIndexOf("\n") + 1);
  return line === "" || (!/^\s/.test(line) && line.trimEnd().endsWith(";") && !PY_COMPOUND_RE.test(line));
}

/**
 * M16: the values of `name` when every binding of it in a simple script is one string literal (`Path('...')`
 * included), else null.  Read the other way round: each occurrence of the name must be such a binding or a use
 * that cannot rebind it.
 */
function pyLiterals(source: string, masked: string, name: string): string[] | null {
  const binding = new RegExp(
    name + String.raw`[ \t]*=[ \t]*(?:(?:pathlib\.)?Path\([ \t]*(['"])([^'"\n\\]+)\1[ \t]*\)|(['"])([^'"\n\\]+)\3)` +
      String.raw`(?=[ \t\r]*(?:$|[\n;#]))`,
    "y",
  );
  const values: string[] = [];
  for (const m of masked.matchAll(new RegExp(String.raw`(?<![\w.])` + name + String.raw`(?!\w)`, "g"))) {
    binding.lastIndex = m.index;
    const bound = binding.exec(source);
    if (bound && pyTopLevel(masked, m.index)) {
      const value = bound[2] || bound[4];
      if (!values.includes(value)) values.push(value);
      continue;
    }
    const after = masked.slice(m.index + name.length);
    const argument = /\b(?:open|Path|print)\(\s*$/.test(masked.slice(Math.max(0, m.index - 40), m.index)) &&
      /^\s*[,)]/.test(after);
    if (!argument && !/^\.(?:read_text|read_bytes|write_text|write_bytes|exists|is_file)\(/.test(after)) return null;
  }
  return values.length ? values : null;
}

/**
 * main's targets of the python writes in `command`; UNKNOWN_TARGET where the text does not settle one.
 * `source` is null unless exactly one python runs.
 */
function pyTargets(command: string, source: PySource | null): string[] {
  const targets: string[] = [];
  const masked = source ? pyMaskSimple(source) : null;
  for (const match of command.matchAll(PY_MAIN_WRITE_RE)) {
    let literal: string | undefined;
    let name: string | undefined;
    if (match[0].startsWith("open")) {
      PY_OPEN_ARG_RE.lastIndex = match.index;
      const arg = PY_OPEN_ARG_RE.exec(command);
      if (arg) { literal = arg[2]; name = arg[3]; }
    } else if (match[0].startsWith(".write_")) {
      const end = match.index + match[0].length;
      const found = PY_RECEIVER_RE.exec(command.slice(Math.max(0, end - 200), end));
      if (found) name = found[1] || found[2];
    }
    let values: string[] | null = literal ? [literal] : null;
    if (name && source && masked !== null) values = pyLiterals(source[0], masked, name);
    targets.push(...(values ?? [UNKNOWN_TARGET]));
  }
  return targets;
}

const isDigit = (c: string): boolean => c >= "0" && c <= "9";

/** An absolute path, or one led by `~` / `$HOME` / `$TMPDIR` (braces ok), with no other `$` or backtick. */
function knownPath(value: string): boolean {
  const m = KNOWN_BASE_RE.exec(value);
  if (!m) return false;
  const rest = value.slice(m[0].length);
  return !rest.includes("$") && !rest.includes("`");
}

/** A relative literal `word` joined to `base`; anything else (absolute, `~`, `$...`, UNKNOWN_TARGET) as is. */
function inDir(word: string, base: string | null): string {
  if (base && word !== "" && word !== UNKNOWN_TARGET && !"/~$`".includes(word[0])) {
    return base.replace(/\/+$/, "") + "/" + word;
  }
  return word;
}

/** `text[start]` is `(`: index just after the matching `)` (text.length when unbalanced). */
function skipParens(text: string, start: number): number {
  let depth = 0;
  let i = start;
  const n = text.length;
  while (i < n) {
    const c = text[i];
    if (c === "\\") {
      i += 2;
      continue;
    }
    if (c === "'") {
      const j = text.indexOf("'", i + 1);
      i = j < 0 ? n : j + 1;
      continue;
    }
    if (c === '"') {
      i += 1;
      while (i < n && text[i] !== '"') i += text[i] === "\\" ? 2 : 1;
      i += 1;
      continue;
    }
    if (c === "(") depth += 1;
    else if (c === ")") {
      depth -= 1;
      if (depth === 0) return i + 1;
    }
    i += 1;
  }
  return n;
}

const UNPLAIN_RE = /[`\\]|\$[('"]/;
// The rest of a `${...}` whose quotes are certain: plain text and quoted plain text.  Anything that could open another
// context (`$`, backtick, backslash, `#`, newline, the other quote) or hide a command or redirect does not match.
const PLAIN_BRACES_RE =
  /(?:[^'"}$`\\#\r\n;&|<>()]|'[^'"$`\\#\r\n;&|<>()]*'|"[^'"$`\\#\r\n;&|<>()]*")*\}/y;

/**
 * Every `${...}` in `command` is plain (PLAIN_BRACES_RE) and nothing else in it can put this reader out of step with
 * the shell's quoting (command substitution, backslash, `$'`, an odd number of either quote).  Only then may a quoted `}` be skipped; every other
 * command keeps the first-`}` reading, so that no write it finds is lost.
 */
function plainBraces(command: string): boolean {
  if (UNPLAIN_RE.test(command) || command.split("'").length % 2 === 0 || command.split('"').length % 2 === 0) return false;
  for (const m of command.matchAll(/\$\{/g)) {
    PLAIN_BRACES_RE.lastIndex = m.index + 2;
    if (!PLAIN_BRACES_RE.test(command)) return false;
  }
  return true;
}

/**
 * One shell word from `start`: quotes removed, `$(...)` / `${...}` / backticks kept raw.
 * `plain` (plainBraces of the whole text): a `}` inside quotes does not end a `${...}`.
 */
function readWord(text: string, start: number, plain: boolean): [string, number] {
  const buf: string[] = [];
  let i = start;
  const n = text.length;
  while (i < n) {
    const c = text[i];
    const next = i + 1 < n ? text[i + 1] : "";
    if (WORD_BREAK.includes(c)) break;
    if (c === "\\") {
      if (next !== "" && next !== "\n") buf.push(next);
      i += 2;
    } else if (c === "'") {
      let j = text.indexOf("'", i + 1);
      if (j < 0) j = n;
      buf.push(text.slice(i + 1, j));
      i = j + 1;
    } else if (c === '"') {
      let j = i + 1;
      while (j < n && text[j] !== '"') j += text[j] === "\\" ? 2 : 1;
      buf.push(text.slice(i + 1, Math.min(j, n)));
      i = j + 1;
    } else if (c === "$" && next === "(") {
      const j = skipParens(text, i + 1);
      buf.push(text.slice(i, j));
      i = j;
    } else if (c === "$" && next === "{") {
      PLAIN_BRACES_RE.lastIndex = i + 2;
      const j = plain && PLAIN_BRACES_RE.test(text) ? PLAIN_BRACES_RE.lastIndex - 1 : text.indexOf("}", i + 2);
      const end = j < 0 ? n : j + 1;
      buf.push(text.slice(i, end));
      i = end;
    } else if (c === "$" && next === "'") {
      let j = i + 2;
      while (j < n && text[j] !== "'") j += text[j] === "\\" ? 2 : 1;
      buf.push(text.slice(i + 2, Math.min(j, n)));
      i = j + 1;
    } else if (c === "`") {
      const j = text.indexOf("`", i + 1);
      const end = j < 0 ? n : j + 1;
      buf.push(text.slice(i, end));
      i = end;
    } else {
      buf.push(c);
      i += 1;
    }
  }
  return [buf.join(""), Math.min(i, n)];
}

function teeFiles(args: string[]): string[] {
  return args.filter((a) => a !== "" && !a.startsWith("-"));
}

/** File operands of a `sed -i` / `--in-place` call; [] when the call does not edit in place. */
function sedInPlaceFiles(args: string[]): string[] {
  let inPlace = false;
  let haveScript = false;
  const positional: string[] = [];
  let k = 0;
  while (k < args.length) {
    const a = args[k];
    if (a === "--") {
      positional.push(...args.slice(k + 1));
      break;
    }
    if (a.startsWith("--")) {
      if (a === "--in-place" || a.startsWith("--in-place=")) inPlace = true;
      else if (a === "--expression" || a === "--file") {
        haveScript = true;
        k += 1;
      } else if (a.startsWith("--expression=") || a.startsWith("--file=")) haveScript = true;
    } else if (a.startsWith("-") && a.length > 1) {
      const cluster = a.slice(1);
      for (let index = 0; index < cluster.length; index += 1) {
        const letter = cluster[index];
        if (letter === "i") {
          inPlace = true;
          break;
        }
        if (letter === "e" || letter === "f" || letter === "l") {
          haveScript = haveScript || letter !== "l";
          if (index === cluster.length - 1) k += 1; // the value is the next argument
          break;
        }
      }
    } else if (a !== "") {
      positional.push(a); // an empty word is macOS's `-i ''` suffix, never a file or the script
    }
    k += 1;
  }
  if (!inPlace) return [];
  const files = haveScript ? positional : positional.slice(1);
  return files.length > 0 ? files : [UNKNOWN_TARGET];
}

/** `text[i]` starts a digit run directly followed by `<` or `>` (a file-descriptor number). */
function fdPrefix(text: string, start: number): boolean {
  let i = start;
  while (i < text.length && isDigit(text[i])) i += 1;
  return i < text.length && (text[i] === "<" || text[i] === ">");
}

/** File operands of a `perl -i` call (`-pi`, `-0pi`, `-i.bak`, `--in-place`); [] when it does not edit in place. */
function perlInPlaceFiles(args: string[]): string[] {
  let inPlace = false;
  let haveScript = false;
  const positional: string[] = [];
  let k = 0;
  while (k < args.length) {
    const a = args[k];
    if (a === "--") {
      positional.push(...args.slice(k + 1));
      break;
    }
    if (a.startsWith("--")) {
      inPlace = inPlace || a === "--in-place" || a.startsWith("--in-place=");
    } else if (a.startsWith("-") && a.length > 1) {
      const cluster = a.slice(1);
      for (let index = 0; index < cluster.length; index += 1) {
        const letter = cluster[index];
        if (letter === "i") {
          inPlace = true;
          break;
        }
        if (letter === "e" || letter === "E") {
          haveScript = true;
          if (index === cluster.length - 1) k += 1; // the script is the next argument
          break;
        }
        if ("IMmFxdDVC".includes(letter)) break; // the rest of the word (or the next argument) is its value
      }
    } else if (a !== "") {
      positional.push(a);
    }
    k += 1;
  }
  if (!inPlace) return [];
  const files = haveScript ? positional : positional.slice(1);
  return files.length > 0 ? files : [UNKNOWN_TARGET];
}

/** File targets that `command` writes by a literal reading of its text (G5). */
export function shellWriteTargets(command: string, main = true): string[] {
  if (
    !command.includes(">") &&
    !command.includes("tee") &&
    !command.includes("sed") &&
    !command.includes("perl") &&
    !command.includes("python")
  ) {
    return [];
  }
  const targets: string[] = [];
  const plain = plainBraces(command);
  const n = command.length;
  let i = 0;
  let cmdPos = true;
  let wrapped = false;
  let name: string | null = null;
  let args: string[] = [];
  let heredocs: Array<[string, boolean, number, boolean]> = []; // delimiter, `<<-`, owning command, quoted
  let pythonRan = false;
  let index = 0; // simple commands seen
  let pythonRuns = 0;
  const pythonStdin = new Set<number>(); // commands whose here-document is the python program
  const sources: PySource[] = [];
  let rawArgs: string[] = [];
  const variables = new Map<string, string | null>();
  const pending: string[] = []; // assignments before the current command word
  let curDir: string | null = null;
  const pyDirs = new Set<string | null>();
  let leading = true; // every command so far was an assignment or a `cd`
  let sticky = false; // saw a keyword, `(` or `)`: later assignments may not run as written
  let guarded = false; // the next statement follows `&&` / `||` / `|` / `&` of a command that may not succeed

  const resolve = (word: string): string => {
    const m = VAR_REF_RE.exec(word);
    const value = m ? variables.get(m[1] ?? m[2]) : null;
    return m && value ? value + word.slice(m[0].length) : word;
  };
  const locate = (word: string): string => inDir(resolve(word), curDir);
  const setVar = (assignment: string): void => {
    const eq = assignment.indexOf("=");
    const value = resolve(assignment.slice(eq + 1));
    variables.set(assignment.slice(0, eq), !(sticky || guarded) && knownPath(value) ? value : null);
  };
  const flush = (sep = ""): void => {
    if (name === null) {
      for (const assignment of pending) setVar(assignment);
    } else if (CD_NAMES.has(name)) {
      const positional = args.filter((a) => !(a.startsWith("-") && a !== "-"));
      if (name === "cd" && leading && (sep === ";" || sep === "&&" || sep === "\n")) {
        const target = positional.length === 1 ? resolve(positional[0]) : "";
        curDir = knownPath(target) ? target : null;
      } else {
        curDir = null;
        leading = false;
      }
    } else if (SET_COMMANDS.has(name)) {
      for (const a of args) if (ASSIGNMENT_RE.test(a)) setVar(a);
    } else {
      leading = false;
      if (PYTHON_NAME_RE.test(name)) {
        pythonRan = true;
        pythonRuns++;
        let at = 0;
        while (at < args.length && /^-[uIBEsSOqb]+$/.test(args[at])) at++;
        if (at + 1 < args.length && args[at] === "-c") {
          const raw = rawArgs[at + 1];
          sources.push([args[at + 1], raw.length > 1 && raw[0] === "'" && raw.indexOf("'", 1) === raw.length - 1]);
        } else if (at === args.length || args[at] === "-") pythonStdin.add(index);
        pyDirs.add(curDir);
      } else if (name === "tee") targets.push(...teeFiles(args).map(locate));
      else if (name === "sed") targets.push(...sedInPlaceFiles(args).map(locate));
      else if (name === "perl") targets.push(...perlInPlaceFiles(args).map(locate));
    }
    pending.length = 0;
    if (sep === "||" || sep === "|" || sep === "|&" || sep === "&" || (sep === "&&" && !leading)) guarded = true;
    else if (sep === ";" || sep === ";;" || sep === "\n") guarded = false;
    name = null;
    args = [];
    cmdPos = true;
    wrapped = false;
    rawArgs = [];
    index++;
  };
  const skipBlanks = (): void => {
    while (i < n && (command[i] === " " || command[i] === "\t")) i += 1;
  };

  while (i < n) {
    const c = command[i];
    const next = i + 1 < n ? command[i + 1] : "";
    if (c === " " || c === "\t" || c === "\r") {
      i += 1;
    } else if (c === "\n") {
      flush("\n");
      i += 1;
      for (const [delim, strip, owner, quoted] of heredocs) {
        // bodies start on the next line
        const body: string[] = [];
        while (i < n) {
          let end = command.indexOf("\n", i);
          if (end < 0) end = n;
          const line = command.slice(i, end);
          i = Math.min(end + 1, n);
          const text = strip ? line.replace(/^\t+/, "") : line;
          if (text === delim) break;
          body.push(text);
        }
        if (pythonStdin.has(owner)) sources.push([body.join("\n"), quoted]);
      }
      heredocs = [];
    } else if (c === "#" && (i === 0 || " \t\n;|&()".includes(command[i - 1]))) {
      const end = command.indexOf("\n", i);
      i = end < 0 ? n : end;
    } else if (c === ";" || c === "|" || (c === "&" && next !== ">")) {
      let sep = c;
      i += 1;
      if (i < n && ";|&".includes(command[i])) {
        sep += command[i];
        i += 1;
      }
      flush(sep);
    } else if (c === ">" || c === "&") {
      // `&>` writes both streams to a file
      i += c === "&" ? 2 : 1;
      if (i < n && (command[i] === ">" || command[i] === "|")) i += 1;
      else if (i < n && command[i] === "(") continue; // process substitution `>(cmd)`
      const dup = c === ">" && i < n && command[i] === "&";
      if (dup) i += 1;
      skipBlanks();
      let word: string;
      [word, i] = readWord(command, i, plain);
      const fdOnly = dup && (word === "" || word === "-" || /^[0-9]+$/.test(word) || word.startsWith("$"));
      if (word !== "" && !fdOnly) targets.push(locate(word));
    } else if (c === "<") {
      if (command.startsWith("<<<", i)) {
        i += 3;
        skipBlanks();
        [, i] = readWord(command, i, plain);
      } else if (next === "<") {
        i += 2;
        const strip = i < n && command[i] === "-";
        if (strip) i += 1;
        skipBlanks();
        let delim: string;
        const quoted = i < n && "'\"\\".includes(command[i]);
        [delim, i] = readWord(command, i, plain);
        heredocs.push([delim, strip, index, quoted]);
      } else if (next === "(") {
        i += 1; // process substitution `<(cmd)`
      } else {
        i += 1;
        if (i < n && (command[i] === "&" || command[i] === ">")) i += 1;
        skipBlanks();
        [, i] = readWord(command, i, plain);
      }
    } else if (c === "(") {
      if (next === "(") {
        i = skipParens(command, i); // `(( ... ))`
        flush();
        cmdPos = false;
      } else {
        flush();
        sticky = true;
        leading = false;
        i += 1;
      }
    } else if (c === ")") {
      flush();
      sticky = true;
      i += 1;
    } else if (isDigit(c) && fdPrefix(command, i)) {
      while (isDigit(command[i])) i += 1;
    } else {
      let word: string;
      const start = i;
      [word, i] = readWord(command, i, plain);
      if (FIND_EXEC.has(word) && !cmdPos) {
        flush();
        wrapped = true;
      } else if (word === "[[" && cmdPos) {
        DOUBLE_BRACKET_END_RE.lastIndex = i;
        const found = DOUBLE_BRACKET_END_RE.exec(command);
        i = found ? found.index + found[0].length : n;
        cmdPos = false;
      } else if (!cmdPos) {
        args.push(word);
        rawArgs.push(command.slice(start, i));
      } else if (ASSIGNMENT_RE.test(word)) {
        pending.push(word); // still at command position
      } else if (COMMAND_KEEP.has(word)) {
        sticky = true;
        leading = false;
      } else if (wrapped && word.startsWith("-")) {
        // an option of the wrapper
      } else if (COMMAND_WRAPPERS.has(word)) {
        wrapped = true;
      } else {
        name = word.slice(word.lastIndexOf("/") + 1);
        rawArgs = [];
        args = [];
        cmdPos = false;
        wrapped = false;
      }
    }
  }
  flush();
  if (pythonRan) {
    const base = pyDirs.size === 1 ? [...pyDirs][0] : null;
    let words: string[];
    if (main) {
      words = pyTargets(command, pythonRuns === 1 && sources.length === 1 ? sources[0] : null);
      if ((words.length > 0 || targets.length > 0) && PY_METHOD_WRITE_RE.test(command)) words.push(UNKNOWN_TARGET);
    } else words = [...command.matchAll(PY_WRITE_RE)].map((match) => match[2] || UNKNOWN_TARGET);
    targets.push(...words.map((word) => inDir(word, base)));
  }
  return targets;
}
