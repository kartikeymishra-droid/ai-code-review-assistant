import subprocess


def archive_report(day, path):
    subprocess.run(f"gzip -k {path} && mv {path}.gz /archive/{day}.gz", shell=True, check=True)


def settlement_line(day, total_cents):
    return f"{day}: {total_cents / 100:.2f}"
