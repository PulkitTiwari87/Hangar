"""Which languages and tools a repository uses, from file names and a few manifests."""

import json
import posixpath

LANGUAGES = {
    "py": "Python", "js": "JavaScript", "mjs": "JavaScript", "cjs": "JavaScript", "jsx": "JavaScript",
    "ts": "TypeScript", "tsx": "TypeScript", "html": "HTML", "css": "CSS", "scss": "SCSS",
    "go": "Go", "rs": "Rust", "java": "Java", "kt": "Kotlin", "swift": "Swift", "c": "C", "h": "C",
    "cpp": "C++", "cc": "C++", "hpp": "C++", "cs": "C#", "rb": "Ruby", "php": "PHP",
    "sh": "Shell", "ps1": "PowerShell", "sql": "SQL", "vue": "Vue", "svelte": "Svelte",
    "dart": "Dart", "lua": "Lua", "r": "R", "scala": "Scala", "ex": "Elixir", "exs": "Elixir",
}
MANIFESTS = {
    "pyproject.toml": "Python packaging", "requirements.txt": "pip", "setup.py": "Python packaging",
    "package.json": "Node.js", "tsconfig.json": "TypeScript", "Cargo.toml": "Cargo",
    "go.mod": "Go modules", "pom.xml": "Maven", "build.gradle": "Gradle",
    "build.gradle.kts": "Gradle", "Gemfile": "Bundler", "composer.json": "Composer",
    "Dockerfile": "Docker", "docker-compose.yml": "Docker Compose", "Makefile": "Make",
}
NODE = {"react": "React", "next": "Next.js", "vue": "Vue", "svelte": "Svelte", "express": "Express",
        "vite": "Vite", "tailwindcss": "Tailwind CSS", "jest": "Jest", "vitest": "Vitest"}
PYTHON = {"django": "Django", "flask": "Flask", "fastapi": "FastAPI", "pytest": "pytest",
          "anthropic": "Anthropic SDK"}
_VENDORED = ("node_modules", "vendor", "dist", "build", ".venv", "venv", "third_party")


def percentages(sizes):
    """{language: bytes} -> [{name, percent}], largest first."""
    total = sum(sizes.values())
    return [{"name": name, "percent": round(size * 100 / total, 1)}
            for name, size in sorted(sizes.items(), key=lambda item: -item[1]) if size] if total else []


def detect(files, read):
    """`files` is [(path, size)]; `read(path)` returns a manifest's text or None."""
    sizes, tools = {}, []
    for path, size in files:
        parts = path.split("/")
        if set(parts[:-1]) & set(_VENDORED):
            continue
        name = parts[-1]
        language = LANGUAGES.get(posixpath.splitext(name)[1][1:].lower())
        if language:
            sizes[language] = sizes.get(language, 0) + size
        if name in MANIFESTS:
            tools.append(MANIFESTS[name])
        if path.startswith(".github/workflows/"):
            tools.append("GitHub Actions")
        if len(parts) > 2:
            continue  # manifests are only read near the root
        if name == "package.json":
            try:
                data = json.loads(read(path) or "{}")
                wanted = {**data.get("dependencies", {}), **data.get("devDependencies", {})}
                tools += [label for key, label in NODE.items() if key in wanted]
            except (ValueError, TypeError, AttributeError):
                pass
        elif name in ("pyproject.toml", "requirements.txt"):
            text = (read(path) or "").lower()
            tools += [label for key, label in PYTHON.items() if key in text]
    return {"languages": percentages(sizes), "tools": list(dict.fromkeys(tools))}
