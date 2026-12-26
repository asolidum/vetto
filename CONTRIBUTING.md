## Commit Message Format

This project adheres to Angular style commits.  Every commit message consists of a **header**, an optional **body**, and an optional **footer**:

```text
<type>: <subject>

[optional body]

[optional footer(s)]
```

### Header Rules

* **`<type>`** *(required)*: Describes the kind of change being made.
* **`<subject>`** *(required)*: A concise, imperative summary of the change.
  * Use the imperative, present tense: *"add"* not *"added"* or *"adds"*.
  * Start with lowercase and do **not** end with a period (`.`).
  * Keep the header under **72 characters** when possible.

### Supported Types

| Type | When to Use | Example for Vetto |
| :--- | :--- | :--- |
| `feat` | A new user-facing feature | `feat: verify EXIF capture date against Info panel` |
| `fix` | A bug fix | `fix: ignore accounts.google.com photo links` |
| `docs` | Documentation-only changes | `docs: add Chrome CDP verification steps` |
| `style` | Formatting, whitespace, or lint changes (no logic change) | `style: normalize bold emphasis and spacing` |
| `refactor` | Code restructuring that neither fixes a bug nor adds a feature | `refactor: extract date parsing into helper` |
| `perf` | A code change that improves performance | `perf: block image and video CDN routes` |
| `test` | Adding missing tests or correcting existing tests | `test: cover filename timestamp fallback` |
| `build` | Changes affecting the build system or dependencies | `build: require playwright 1.65+` |
| `ci` | Changes to CI/CD configuration files and scripts | `ci: run ruff and pytest on pull requests` |
| `chore` | Routine maintenance, `.gitignore`, or housekeeping | `chore: add chrome-cdp-profile to gitignore` |
| `revert` | Reverts a previous commit | `revert: fix: ignore accounts.google.com photo links` |

### Body & Footer (Optional)

* **Body:** Use the body to explain *what* changed and *why* (not *how*). Separate it from the header with a single blank line.
* **Breaking Changes:** Start the footer with `BREAKING CHANGE:` followed by a description of the change and migration notes.
* **Issue References:** Reference related GitHub issues in the footer (e.g., `Closes #12`).

### Example with Body and Footer

```
fix: snapshot search result hrefs before navigating

Previously, iterating over the Playwright locator and navigating to each
photo page invalidated the remaining locators, causing a timeout on the
second result. Collecting the href strings into a list before looping
keeps navigation reliable across multiple matching files.

Closes #14
```
