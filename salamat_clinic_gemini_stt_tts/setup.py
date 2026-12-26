"""Install the project dependencies with the current Python interpreter."""

import subprocess
import sys
from pathlib import Path


if __name__ == "__main__":
    requirements = Path(__file__).with_name("requirements.txt")
    subprocess.run([sys.executable, "-m", "pip", "install", "-r", str(requirements)], check=True)
