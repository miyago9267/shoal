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
 * PY_WRITE_RE (a name bound only to string literals resolves to them, M16; literal-mode `open(..., 'w|a|x')`, `.write_text(` / `.write_bytes(`, `shutil.copy*(` /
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
  String.raw`\bopen\(\s*(?:(?!\bopen\()[^\n]){0,200}?,\s*(?:mode=)?['"][rbt]*[wax][rbt+]*['"]` +
    String.raw`|\.write_(?:text|bytes)\(` +
    String.raw`|\bshutil\.(?:copy\w*|move)\(` +
    String.raw`|\bos\.(?:remove|unlink|rename|replace)\(`,
  "g",
);

// A write whose target can be read off: the first argument of `open` is one literal or name, and no parenthesis
// separates it from the mode; `name.write_*(` / `Path(name).write_*(`.
const PY_OPEN_ARG_RE =
  /open\(\s*(?:(['"])([^'"\n]*)\1|([A-Za-z_]\w*))\s*,(?:[^()\n]{0,200}?,)?\s*(?:mode=)?['"][rbt]*[wax][rbt+]*['"]/y;
const PY_RECEIVER_RE =
  /(?:(?<![\w.])(?:pathlib\.)?Path\(\s*([A-Za-z_]\w*)\s*\)|(?<![\w.])([A-Za-z_]\w*))\.write_(?:text|bytes)\($/;
const PY_MASK_RE =
  /'''[\s\S]*?'''|"""[\s\S]*?"""|'(?:\\[\s\S]|[^'\\\n])*'|"(?:\\[\s\S]|[^"\\\n])*"|#[^\n]*/g;
/** Ways to rebind a name that leave no trace of it. */
const PY_DYNAMIC_RE = /\b(?:exec|eval|globals|locals|vars|__dict__|setattr)\b|\bimport[ \t]*\*/;

/** `command` with the comments and string contents (not f-strings) of the here-document bodies blanked. */
function pyMask(command: string, bodies: Array<[number, number]>): string {
  for (const [start, end] of bodies) {
    const body = command.slice(start, end).replace(PY_MASK_RE, (text: string, offset: number, whole: string) => {
      const before = whole.slice(Math.max(0, offset - 2), offset).toLowerCase();
      return text[0] !== "#" && before.includes("f") ? text : text.replace(/[^\n]/g, " ");
    });
    command = command.slice(0, start) + body + command.slice(end);
  }
  return command;
}

/**
 * M16: the values of `name` when every binding of it in `command` is one string literal (`Path('...')`
 * included), else null.  Read the other way round: each occurrence of the name must be such a binding or a use
 * that cannot rebind it.
 */
function pyLiterals(command: string, masked: string, name: string): string[] | null {
  if (PY_DYNAMIC_RE.test(masked)) return null;
  const binding = new RegExp(
    String.raw`((?:^|[\n;]|-c[ \t]+["'])[ \t]*)(` + name + String.raw`)[ \t]*=[ \t]*` +
      String.raw`(?:(?:pathlib\.)?Path\([ \t]*(['"])([^'"\n\\]+)\3[ \t]*\)|(['"])([^'"\n\\]+)\5)` +
      String.raw`(?=[ \t\r]*(?:$|[\n;#]|["'][ \t]*(?:$|[\n;&|<>)])))`,
    "g",
  );
  const bound = new Map<number, string>();
  for (const m of command.matchAll(binding)) bound.set(m.index + m[1].length, m[4] || m[6]);
  const values: string[] = [];
  for (const m of masked.matchAll(new RegExp(String.raw`(?<![\w.])` + name + String.raw`(?!\w)`, "g"))) {
    const value = bound.get(m.index);
    if (value !== undefined) {
      if (!values.includes(value)) values.push(value);
      continue;
    }
    const after = masked.slice(m.index + name.length);
    const argument = /(?<!def )\b(?:open|Path|print)\(\s*$/.test(masked.slice(Math.max(0, m.index - 40), m.index)) &&
      /^\s*[,)]/.test(after);
    if (!argument && !/^\.(?:read_text|read_bytes|write_text|write_bytes|exists|is_file)\(/.test(after)) return null;
  }
  return values.length ? values : null;
}

/** The targets of every python write in `command`; UNKNOWN_TARGET where the text does not settle one. */
function pyTargets(command: string, bodies: Array<[number, number]>): string[] {
  const targets: string[] = [];
  let masked: string | null = null;
  for (const match of command.matchAll(PY_WRITE_RE)) {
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
    if (name) {
      masked ??= pyMask(command, bodies);
      values = pyLiterals(command, masked, name);
    }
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

/** One shell word from `start`: quotes removed, `$(...)` / `${...}` / backticks kept raw. */
function readWord(text: string, start: number): [string, number] {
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
      const j = text.indexOf("}", i + 2);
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
export function shellWriteTargets(command: string): string[] {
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
  const n = command.length;
  let i = 0;
  let cmdPos = true;
  let wrapped = false;
  let name: string | null = null;
  let args: string[] = [];
  let heredocs: Array<[string, boolean]> = [];
  let pythonRan = false;
  const bodies: Array<[number, number]> = []; // here-document bodies, for the python reading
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
      for (const [delim, strip] of heredocs) {
        // bodies start on the next line
        const start = i;
        while (i < n) {
          let end = command.indexOf("\n", i);
          if (end < 0) end = n;
          const line = command.slice(i, end);
          i = Math.min(end + 1, n);
          if ((strip ? line.replace(/^\t+/, "") : line) === delim) break;
        }
        bodies.push([start, i]);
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
      [word, i] = readWord(command, i);
      const fdOnly = dup && (word === "" || word === "-" || /^[0-9]+$/.test(word) || word.startsWith("$"));
      if (word !== "" && !fdOnly) targets.push(locate(word));
    } else if (c === "<") {
      if (command.startsWith("<<<", i)) {
        i += 3;
        skipBlanks();
        [, i] = readWord(command, i);
      } else if (next === "<") {
        i += 2;
        const strip = i < n && command[i] === "-";
        if (strip) i += 1;
        skipBlanks();
        let delim: string;
        [delim, i] = readWord(command, i);
        heredocs.push([delim, strip]);
      } else if (next === "(") {
        i += 1; // process substitution `<(cmd)`
      } else {
        i += 1;
        if (i < n && (command[i] === "&" || command[i] === ">")) i += 1;
        skipBlanks();
        [, i] = readWord(command, i);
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
      [word, i] = readWord(command, i);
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
        args = [];
        cmdPos = false;
        wrapped = false;
      }
    }
  }
  flush();
  if (pythonRan) {
    const base = pyDirs.size === 1 ? [...pyDirs][0] : null;
    targets.push(...pyTargets(command, bodies).map((word) => inDir(word, base)));
  }
  return targets;
}
