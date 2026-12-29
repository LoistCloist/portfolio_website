# Code map

Turns any codebase into an interactive map: one HTML page where every file is a block inside its folder, with lines for what imports what.

```
python3 codemap.py                      # the current folder
python3 codemap.py ~/code/my-app --open # a folder, opened in your browser
python3 codemap.py owner/repo           # a GitHub repository (needs git)
```

Needs Python 3.9 or newer and nothing else. It only reads your code. The page works offline and holds file and package names, line counts and links, never the code itself.

- Bigger blocks have more lines. Darker blocks are imported by more files.
- Select a file or folder to see its links: blue for what it imports, red for what imports it.
- **Show affected** highlights every file a change could reach.

It follows imports in JavaScript, TypeScript, Python, Solidity, Go, Rust, Java, Kotlin, Scala, C, C++, Godot and Terraform, with basic support for Ruby, CSS and HTML. Files in other languages appear without links. Calls between services, such as HTTP requests, are not shown.
