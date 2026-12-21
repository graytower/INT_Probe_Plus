"""Build the Linux solvers from the published Blossom V source archive."""

import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parent
ARCHIVE_SHA = "6bb2fabaa4a5eb957385c81f2cdad139454afebbdb19d6deea61ced5f7c06489"
PMMAIN_SHA = "05a4b408206153cab3a1cc8a6d7dc798bb10790cd71157f0f9be49cf57b59777"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def quiet_main(data):
    """Reproduce the seven disabled progress prints in the INT-probe copy.

    The controller reads solver output from stdout. Keep the existing flushes.
    Only apply the line numbers to the exact v2.05 file.
    """
    if digest(data) != PMMAIN_SHA:
        raise ValueError("Unexpected Blossom V source in PMmain.cpp")
    lines = data.decode("latin1").splitlines(keepends=True)
    for number in (280, 454, 458, 461, 466):
        text = lines[number - 1]
        prefix, message = text.split("printf(", 1)
        indent = prefix[: len(prefix) - len(prefix.lstrip())]
        head = prefix.rstrip(" {")
        if number == 454:
            head += " "
        body = ["//printf(" + message.split(";", 1)[0] + ";"]
        if "fflush" in message:
            body.append(
                message.split(";", 1)[1].strip(" }\n") + (" " if number in (454, 466) else "")
            )
        lines[number - 1] = (
            head
            + "\n"
            + indent
            + "{\n"
            + "".join(indent + "\t" + line + "\n" for line in body)
            + indent
            + "}\n"
        )
    for number in (687, 688):
        lines[number - 1] = lines[number - 1].replace("printf(", "//printf(", 1)
    return "".join(lines).encode("latin1")


def prepare(source, kernel):
    """Read only the 17 files used for matching. Leave the source unchanged."""
    pins = {}
    for line in (ROOT / "common/blossom.sha256").read_text().splitlines():
        expected, name = line.split()
        pins[name] = expected
    if source.is_dir():
        files = {name: (source / name).read_bytes() for name in pins}
    else:
        if digest(source.read_bytes()) != ARCHIVE_SHA:
            raise ValueError("Expected the Blossom V v2.05 source archive listed in README.md")
        with tarfile.open(source, "r:gz") as archive:
            files = {
                name: archive.extractfile("blossom5-v2.05.src/" + name).read() for name in pins
            }
    for name, data in files.items():
        if name == "PMmain.cpp" and digest(data) != pins[name]:
            data = quiet_main(data)
        if digest(data) != pins[name]:
            raise ValueError(f"Blossom V file does not match the experiment: {name}")
        dst = kernel / name
        dst.parent.mkdir(exist_ok=True, parents=True)
        dst.write_bytes(data)
    print(f"Verified all {len(files)} Blossom V source files.", flush=True)


def compile_solvers(work, experiment):
    native = ROOT / experiment / "native"
    output = ROOT / experiment / "bin"
    output.mkdir(exist_ok=True)
    options = [
        "g++",
        "-std=c++11",
        "-O3",
        "-D_NDEBUG",
        "-Inative/kernel",
        "-I.",
        "-I" + str(native),
        "-I" + str(ROOT / "common"),
    ]

    def compile_cpp(*args):
        subprocess.run([*options, *args], cwd=work, check=True)

    # Keep the two experiments' original translation unit and link order.
    sources = sorted(p.relative_to(work) for p in (work / "native/kernel").rglob("*.cpp"))
    if experiment == "size":
        sources.sort(key=lambda p: len(p.parts))
    objects = []
    if experiment == "density":
        for source in sources:
            obj = source.stem + ".o"
            compile_cpp("-c", source, "-o", obj)
            objects.append(obj)

    for method in ("original", "incremental"):
        name = method + "_adapter"
        cpp = [native / (name + ".cpp")]
        if method == "original":
            cpp = ["-DORIGINAL_COARSE_TIMING", *cpp, native / "original_core_coarse.cpp"]
        if experiment == "size":
            # The two size builds used different absolute source paths. Keep
            # their byte lengths in __FILE__ so GCC emits the same offsets for
            # assertion messages without recording a private checkout path.
            prefixes = {
                "original": (
                    "/INT-probe+/experiments/size/original/external/Blossom-V-v2.05/"
                    "INT_Probe-4011939f8d370e51df22167916889809e4230d03/MDCPP_set/MWPM"
                ),
                "incremental": (
                    "/INT-probe+/experiments/size/incremental/native/third_party/blossom5-v2.05.src"
                ),
            }
            path_map = "-fmacro-prefix-map=native/kernel=" + prefixes[method]
            compile_cpp(path_map, *cpp, *sources, "-lrt", "-o", work / name)
        else:
            compile_cpp(*cpp, *objects, "-lrt", "-o", work / name)
        shutil.copy2(work / name, output / name)
        print("Built", (output / name).relative_to(ROOT), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("blossom", type=Path, help="Blossom V v2.05 source tarball or directory")
    parser.add_argument("--only", choices=["size", "density"], help="build one experiment")
    args = parser.parse_args()
    if not sys.platform.startswith("linux") or not shutil.which("g++"):
        parser.error("Build on Linux with g++ installed.")
    with tempfile.TemporaryDirectory(prefix="intprobe-") as tmp:
        work = Path(tmp)
        kernel = work / "native/kernel"
        prepare(args.blossom, kernel)
        (work / "MWPM").symlink_to(kernel, target_is_directory=True)
        for experiment in [args.only] if args.only else ["size", "density"]:
            compile_solvers(work, experiment)


if __name__ == "__main__":
    main()
