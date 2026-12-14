# Development instructions

Lockfiles must be consistent with package metadata. After any change to `pixi.toml`, run `pixi lock`.

Everything runs in a pixi environment.
Any command (like `pytest`) must be prefixed with `pixi run` (e.g. `pixi run pytest`).

Code formatting must align with our standards. Run `pixi run lint` before `git commit`s to ensure this.

<<<<<<< before updating
Order code by the newspaper rule: a module reads top-down, from the high-level entry points to the details. Put a function below the code that calls it, and helpers below their callers. Constants and imports stay at the top. Where Python needs a name to exist when a class is defined (base classes, class attributes such as `scanner = MyScanner()`), define it first, but keep the order otherwise.

When making a PR, split the changes into semantically isolated, self-standing commits. Each commit must pass the checks on its own, and its message explains why the change is made. Don't mix reformatting or reordering with behavior changes in the same commit.
||||||| last update
=======
CI runs the tests and lints (e.g. `pixi run test`, `pixi run lint`) on every PR, and reviewers can see the results.
Do not list these checks in the PR description.
>>>>>>> after updating
