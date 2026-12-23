import subprocess


def thumbnail(name):
    subprocess.run("convert " + name + " -resize 100 out.png", shell=True, check=True)
