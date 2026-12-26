import json
from pathlib import Path
import secrets


def main(root=None):
    root = Path(root) if root is not None else Path(__file__).resolve().parents[1]
    target = root / ".env.local"
    if target.exists():
        raise SystemExit(".env.local already exists; edit it directly. Nothing overwritten.")
    name = input("Your full name exactly as it appears in Jisr: ").strip()
    if not name:
        raise SystemExit("A full name is required.")
    employee_code = input("Your Jisr employee ID / employee number: ").strip()
    if not employee_code:
        raise SystemExit("A Jisr employee ID / employee number is required.")
    template = (root / ".env.example").read_text(encoding="utf-8")
    template = template.replace('EMPLOYEE_FULL_NAME=""',
                                "EMPLOYEE_FULL_NAME=" + json.dumps(name, ensure_ascii=False))
    template = template.replace('JISR_EMPLOYEE_CODE=""',
                                "JISR_EMPLOYEE_CODE=" + json.dumps(employee_code, ensure_ascii=False))
    template = template.replace("\nCRON_SECRET=\n", "\nCRON_SECRET=" + secrets.token_urlsafe(32) + "\n")
    with target.open("x", encoding="utf-8") as file:
        file.write(template)
    print("Saved your full name and employee number in .env.local in dry-run mode.")
    print("Add the API credentials there later.")
    print("For deployment, copy these values into Vercel Environment Variables.")


if __name__ == "__main__":
    main()
