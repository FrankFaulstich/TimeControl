import sys
import subprocess
import os

# Attempt to import importlib.metadata to check installed packages (Python 3.8+)
try:
    from importlib.metadata import distributions
except ImportError:
    try:
        from importlib_metadata import distributions
    except ImportError:
        distributions = None

def _installed_package_names():
    """
    The names of the installed distributions, in lower case.

    One whose metadata cannot be read is left out rather than ending the
    whole check. From Python 3.15 on, a dist-info directory without its
    METADATA file - an interrupted pip leaves one behind - raises
    MetadataNotFound, a FileNotFoundError, and metadata without a Name
    raises KeyError on ['Name']. Up to 3.14 both came back as None.
    """
    names = set()
    for dist in distributions():
        try:
            metadata = dist.metadata
        except FileNotFoundError:
            continue
        name = metadata.get('Name') if metadata else None
        if name:
            names.add(name.lower())
    return names


def check_and_install_requirements():
    """
    Reads requirements.txt, checks for missing packages and installs them.
    """
    requirements_file = 'requirements.txt'
    
    if not os.path.exists(requirements_file):
        print(f"Fehler: '{requirements_file}' wurde nicht gefunden.")
        return

    print(f"Prüfe Abhängigkeiten aus {requirements_file}...")

    requirements_to_install = []
    
    # Read file
    try:
        with open(requirements_file, 'r', encoding='utf-8') as f:
            lines = []
            for line in f:
                line = line.strip()
                if line and not line.startswith('#'):
                    lines.append(line)
    except Exception as e:
        print(f"Fehler beim Lesen der Datei: {e}")
        sys.exit(1)

    if distributions:
        # Determine installed packages (names normalized to lowercase)
        installed_packages = _installed_package_names()
        
        for req in lines:
            # Extract package names (e.g. from 'requests==2.28.1' -> 'requests')
            pkg_name = req.split('==')[0].split('>=')[0].split('<=')[0].split('<')[0].split('>')[0].strip()
            
            if pkg_name.lower() not in installed_packages:
                requirements_to_install.append(req)
    else:
        # Fallback: If we cannot check installed packages, we let pip handle the check
        requirements_to_install = lines

    if requirements_to_install:
        print(f"Fehlende Pakete werden installiert: {', '.join(requirements_to_install)}")
        try:
            # See tt/TimeTracker.py's PIP_INSTALL_TIMEOUT for why this needs an
            # explicit timeout: with no internet connection, DNS resolution can
            # hang far longer than pip's own request timeouts, and
            # subprocess.check_call() has no bound of its own unless given one.
            subprocess.check_call([sys.executable, "-m", "pip", "install"] + requirements_to_install, timeout=120)
            print("\nAlle Abhängigkeiten wurden erfolgreich installiert.")
        except subprocess.CalledProcessError:
            print("\nFehler bei der Installation der Abhängigkeiten.")
            sys.exit(1)
        except subprocess.TimeoutExpired:
            print("\nZeitüberschreitung bei der Installation der Abhängigkeiten (keine Internetverbindung?).")
            sys.exit(1)
    else:
        print("Alle Abhängigkeiten sind bereits erfüllt.")

if __name__ == "__main__":
    check_and_install_requirements()