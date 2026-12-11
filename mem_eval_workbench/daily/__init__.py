"""Daily multi-subject evaluation runner, config loader, SUT resolver, and retention.

Import concrete submodules directly (for example ``mem_eval_workbench.daily.runner``).
The package root stays import-free so every ``python -m mem_eval_workbench.daily.<module>``
worker spawn loads only what it needs and ``runpy`` never sees the target pre-imported.
"""
