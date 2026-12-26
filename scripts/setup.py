from pathlib import Path
import secrets


def main(root=None):
    root = Path(root) if root is not None else Path(__file__).resolve().parents[1]
    target = root / ".env.local"
    if target.exists():
        raise SystemExit(".env.local already exists; edit it directly. Nothing overwritten.")
    template = (root / ".env.example").read_text(encoding="utf-8")
    template = template.replace("\nCRON_SECRET=\n", "\nCRON_SECRET=" + secrets.token_urlsafe(32) + "\n")
    template = template.replace("\nADMIN_SECRET=\n", "\nADMIN_SECRET=" + secrets.token_urlsafe(32) + "\n")
    with target.open("x", encoding="utf-8") as file:
        file.write(template)
    print("Created .env.local with separate admin and cron access keys in dry-run mode.")
    print("Add API credentials, then use ADMIN_SECRET to unlock the website and connect people.")
    print("For deployment, copy these values into Vercel Environment Variables.")


if __name__ == "__main__":
    main()
