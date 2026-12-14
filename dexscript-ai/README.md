# DexScript AI

Offline-first Windows desktop assistant for script generation, code conversion, and language translation.

## First-build status

This repository contains the initial desktop foundation. It is designed to run on Windows 10 22H2 and Windows 11 x64, with CPU-only operation as the baseline. GPU acceleration is optional and is not required.

Included in this first milestone:
- PySide6 desktop interface with Code Studio, Translator, Projects, and Settings views.
- Hardware and operating-system detection.
- SQLite project storage.
- Optional connection to a locally installed Ollama instance.
- Optional offline translation through Argos Translate when language packages are installed.
- Code export and portable launch script.

AI model files and translation packages are deliberately not bundled. Download them separately on a connected machine, then use them locally without an internet connection.

## Requirements

- Windows 10 22H2 or Windows 11, x64.
- 8 GB RAM minimum recommended; 16 GB recommended.
- Python 3.11 or 3.12 for source execution.
- 1 GB free for the application, plus additional disk space for local models and language packs.

The application itself is lightweight. Model memory requirements depend on the model selected. On 8 GB systems, use small quantized models and close other memory-intensive applications.

## Run from source

```powershell
cd dexscript-ai
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
python run.py
```

## Local AI

Install Ollama separately and download a model appropriate for the computer. Start Ollama locally, then open Settings in DexScript AI. The default local endpoint is `http://127.0.0.1:11434`.

DexScript AI sends prompts only to that local endpoint when the user chooses a local model action. No cloud API key is required for this mode.

## Offline translation

Install Argos Translate and download the required language packages while online. Once packages are installed, translation can run locally. The app reports when a language pair is unavailable rather than silently sending text to a cloud service.

## Build portable and installer editions

Use the included `build_windows.ps1` on a Windows build machine. The script runs the unit tests, builds the application folder with PyInstaller, and creates `dist/DexScriptAI-Portable.zip`. If Inno Setup is installed and `ISCC.exe` is on PATH, it also creates a per-user Windows installer. The installer is unsigned in this initial milestone.

## Safety

Generated scripts are displayed for review and are never executed automatically. Review all generated code before running it. Local model availability and hardware performance vary by computer.

## Roadmap

1. Desktop foundation and local persistence.
2. Code generation, conversion, explanation, and validation workflows.
3. Offline translation language-pack management.
4. Local speech recognition and text-to-speech.
5. Portable ZIP and signed installer packaging.
6. Compatibility testing on low-memory and CPU-only Windows machines.


## Current limitations

This is the first implementation milestone, not a finished release. Speech recognition and text-to-speech are not included yet. Script conversion, explanation, and debugging can be requested through the local coding model prompt, but dedicated guided workflows are planned. The executable and installer must be built and tested on Windows; a GitHub source commit alone does not constitute a tested Windows binary.
