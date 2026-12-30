## Useful terminal commands and tools

The project is located at:

`C:\Users\boyth\Documents\GitHub\ChilliCONCarne`

Onyx CLI is already installed and available in PATH.

### Onyx commands

Check that Onyx is available:

```powershell
onyx
```

Import a test CON:

```powershell
onyx import asl.rb3con
```

This successfully creates an `asl_import` folder.

Build an imported project into a new RB3 CON:

```powershell
onyx build asl_import/song.yml --target rb3 --to test_output.rb3con
```

Check Onyx import options:

```powershell
onyx import --help
```

Check build options:

```powershell
onyx build --help
```

Check STFS options:

```powershell
onyx stfs --help
```

### PowerShell project commands

Navigate to the project:

```powershell
cd "C:\Users\boyth\Documents\GitHub\ChilliCONCarne"
```

List all CON files in the current folder:

```powershell
Get-ChildItem -Filter *.rb3con -File
```

Recursively find CON files in subfolders:

```powershell
Get-ChildItem -Filter *.rb3con -File -Recurse
```

Count the CON files:

```powershell
(Get-ChildItem -Filter *.rb3con -File -Recurse).Count
```

Check Python:

```powershell
python --version
```

Check pip:

```powershell
python -m pip --version
```

### Python environment

Create a virtual environment:

```powershell
python -m venv .venv
```

Activate it:

```powershell
.\.venv\Scripts\Activate.ps1
```

Upgrade pip:

```powershell
python -m pip install --upgrade pip
```

Install dependencies from requirements.txt, once it exists:

```powershell
python -m pip install -r requirements.txt
```

Run the application (once implemented):

```powershell
python main.py
```

### Important development instructions

- Run commands from the project directory unless specified otherwise.
- Use `subprocess` to invoke Onyx from Python.
- Always capture stdout, stderr and the return code.
- Handle paths containing spaces correctly.
- Do not use shell string concatenation to build commands. Pass arguments as a list to subprocess.
- Test against `asl.rb3con` first.
- Keep generated files in a temporary working directory until verification succeeds.
- Do not overwrite the original test CON during development.

Before installing new dependencies, inspect what is already installed and choose the smallest reasonable dependency set.