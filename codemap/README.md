# Code map

Turns any codebase into an interactive map you can explore, with plain-English explanations. The result is one HTML page. Inspired by [Understand Anything](https://github.com/Lum1104/Understand-Anything); none of its code is used here.

```
python3 codemap.py ~/code/my-app --open     # map a folder
python3 codemap.py owner/repo               # map a GitHub repository (needs git)
python3 codemap.py . --explain              # add explanations, a tour and walkthroughs
python3 codemap.py . --diff                 # show what your uncommitted changes could affect
python3 codemap.py . --diff main            # the same, compared with a branch
```

Needs Python 3.9 or newer. `--explain` also needs [Claude Code](https://claude.com/claude-code), signed in.

## Exploring the map

- **Graph**: every file is a dot, grouped and coloured by its job. Bigger dots are used by more files.
- **Trace**: what uses a file, what it uses, and what those use in turn.
- **Folders**: every file as a block inside its folder, sized by length.
- **How it works**: the main things the project does, step by step (with `--explain`).
- **Take the tour**: a guided walk through the code in a sensible order.
- **Search** covers names, functions and descriptions, and forgives missing letters.
- **Show affected** highlights every file a change could reach.
- **Simple / Detailed** sets how much technical detail you see.

## What leaves your computer

Without `--explain`, nothing does. With it, the start of each source file (up to 7,000 characters, not tests or docs) is sent to Claude under your own account and counts towards your usage. Answers are kept in `~/.cache/codemap`, so only changed files are sent again. `--model sonnet` gives richer explanations than the default, `haiku`, and uses more.

The page itself holds file, function and package names and descriptions, taken from comments and the README or written by Claude. It holds your code only if you add `--code`, so leave that off for pages you share.

## Limits

- Links are followed in JavaScript, TypeScript, Python, Solidity, Go, Rust, Java, Kotlin, Scala, C, C++, Godot and Terraform, with basic support for Ruby, CSS and HTML.
- Only links written as imports are found. Calls between services, such as HTTP requests, are not.
- Without `--explain`, a file's group is guessed from its name and folder.
- Explanations are written by an AI and can be wrong.
