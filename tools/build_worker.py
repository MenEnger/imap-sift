"""Explicit offline NB-SVM export and allowlisted packaging. No AWS calls."""

import argparse
from collections import Counter
from email.message import EmailMessage
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import sys
from tempfile import NamedTemporaryFile
import warnings
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from sift import model
from sift.features import STRUCTURED, extract

REPO_ROOT = Path(__file__).resolve().parents[1]
AWS_ROOT = REPO_ROOT / "infra" / "aws"
SOURCE_FILES = {
    "worker.py": AWS_ROOT / "worker.py",
    "dynamo.py": AWS_ROOT / "dynamo.py",
    "sift/__init__.py": REPO_ROOT / "sift" / "__init__.py",
    "sift/features.py": REPO_ROOT / "sift" / "features.py",
    "sift/model.py": REPO_ROOT / "sift" / "model.py",
    "sift/classifier.py": REPO_ROOT / "sift" / "classifier.py",
    "sift/mailbox.py": REPO_ROOT / "sift" / "mailbox.py",
    "sift/ledger.py": REPO_ROOT / "sift" / "ledger.py",
    "sift/poll.py": REPO_ROOT / "sift" / "poll.py",
}
SYNTHETIC_THRESHOLD = 0.0


def encode(data) -> bytes:
    return json.dumps(data, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def synthetic_rows():
    # Fictional, small fixtures. The threshold is not calibrated on these rows.
    for group, label in (("meeting", "keep"), ("prize", "spam")):
        for i in range(4):
            mail = EmailMessage()
            mail["From"] = f"{group}@example.test"
            mail["Subject"] = f"{group} {i}"
            mail.set_content((group + " ") * (2 + i))
            yield mail.as_bytes(), label


def reviewed_rows(batches, expected_count):
    from tools.pilot_review import read_mail_bytes
    from tools.train_baseline import CLASSES, read_training_labels

    labels = read_training_labels(batches)
    selected = [(p, CLASSES[label]) for p, label in labels.items() if label in CLASSES]
    if len(selected) != expected_count:
        raise ValueError("training count mismatch")
    for path, label in selected:
        yield read_mail_bytes(path), label


def fit(rows, model_id: str, threshold: float):
    """Reproduce compare_nbsvm.NBSVM after the STRUCTURED vectorizer."""
    import numpy as np
    import scipy
    import sklearn
    from scipy.sparse import csr_matrix
    from sklearn.compose import ColumnTransformer
    from sklearn.feature_extraction import DictVectorizer
    from sklearn.feature_extraction.text import CountVectorizer
    from sklearn.naive_bayes import MultinomialNB
    from sklearn.svm import LinearSVC
    from tools import train_baseline as reference

    seen, features, labels = set(), [], []
    for raw, label in rows:
        digest = sha256(raw).digest()
        if digest in seen:
            raise ValueError("duplicate message")
        seen.add(digest)
        row = extract(raw)
        if row != reference.message_features(raw, preprocessing_version=reference.STRUCTURED)[0]:
            raise ValueError("preprocessing mismatch")
        if not any(len(text) >= 2 for text in row[:3]):
            raise ValueError("no usable text")
        features.append(row)
        labels.append(label)
    if set(labels) != {"keep", "spam"}:
        raise ValueError("both classes required")

    transformers = [
        (field, CountVectorizer(analyzer="char", ngram_range=(2, 4),
                                binary=field == "body", max_features=limit), index)
        for index, (field, limit) in enumerate(zip(model.FIELDS[:3], model.LIMITS[:3]))
        if any(len(row[index]) >= 2 for row in features)
    ]
    transformers.append(("header_link", DictVectorizer(), 3))
    vectorizer = ColumnTransformer(transformers, sparse_threshold=1.0)
    x = csr_matrix(vectorizer.fit_transform(np.asarray(features, dtype=object)))
    nb = MultinomialNB(alpha=1.0, fit_prior=False).fit(x, labels)
    ratio = nb.feature_log_prob_[1] - nb.feature_log_prob_[0]
    svm = LinearSVC(C=1.0, random_state=1212, max_iter=20000).fit(x.multiply(ratio).tocsr(), labels)
    if list(svm.classes_) != ["keep", "spam"] or svm.n_iter_ >= svm.max_iter:
        raise ValueError("classifier did not converge")
    weights = svm.coef_[0]
    coef = ratio * (0.75 * np.mean(np.abs(weights)) + 0.25 * weights)
    columns = {field: {} for field in model.FIELDS}
    for field, _, _ in transformers:
        transformer = vectorizer.named_transformers_[field]
        values = coef[vectorizer.output_indices_[field]]
        columns[field] = dict(zip(transformer.get_feature_names_out(), values.tolist(), strict=True))
    common = dict(format=model.FORMAT, preprocessing_version=STRUCTURED,
                  model_id=model_id, threshold=threshold)
    data = encode(dict(common, intercept=float(svm.intercept_[0]), weights=columns))
    manifest = encode(dict(common, sha256=sha256(data).hexdigest(), dependencies={
        "python": platform.python_version(), "numpy": np.__version__,
        "scikit-learn": sklearn.__version__, "scipy": scipy.__version__,
    }))
    model.Model.decode(manifest, data)
    return (manifest, data), dict(Counter(labels))


def export(directory, payload):
    directory.mkdir(mode=0o700, exist_ok=False)
    for name, data in zip(model.FILES, payload, strict=True):
        with (directory / name).open("xb") as output:
            output.write(data)


def package(directory: Path, output: Path):
    # Validate the actual bytes to be archived. No recursive walk, caches or
    # dependencies from the development machine. Publish without replacing.
    bundle = [(f"model/{name}", (directory / name).read_bytes()) for name in model.FILES]
    loaded = model.Model.decode(*(data for _, data in bundle))
    return dict(model_id=loaded.model_id, threshold=loaded.threshold, **package_files(bundle, output))


def package_classifier(source: Path, output: Path):
    if source.suffix != ".py":
        raise ValueError("classifier must be a Python source file")
    data = source.read_bytes()
    compile(data, "custom_classifier.py", "exec")
    return package_files([("sift/custom_classifier.py", data)], output)


def package_files(bundle, output):
    payload = [(name, path.read_bytes()) for name, path in SOURCE_FILES.items()]
    size = sum(len(data) for _, data in payload + bundle)
    if size >= 250 * 1024 * 1024:
        raise ValueError("package too large")
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output.parent) as temporary:
        with ZipFile(temporary, "w") as archive:
            for name, data in payload + bundle:
                info = ZipInfo(name)
                info.external_attr = 0o100644 << 16
                archive.writestr(info, data, compress_type=ZIP_DEFLATED)
        temporary.flush()
        os.link(temporary.name, output)
    return dict(expanded=size, compressed=output.stat().st_size,
                zip_sha256=sha256(output.read_bytes()).hexdigest())


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="operation", required=True)
    train = commands.add_parser("train")
    train.add_argument("directory", type=Path)
    train.add_argument("--batch", nargs=3, action="append", required=True,
                       metavar=("MANIFEST", "REVIEWS", "REVIEW_MODEL_ID"))
    train.add_argument("--expected-count", required=True, type=int)
    train.add_argument("--model-id", required=True)
    train.add_argument("--threshold", required=True, type=float)
    synthetic = commands.add_parser("synthetic")
    synthetic.add_argument("directory", type=Path)
    build = commands.add_parser("package")
    build.add_argument("directory", type=Path)
    build.add_argument("--output", type=Path, default=AWS_ROOT / "dist" / "worker.zip")
    custom = commands.add_parser("package-classifier")
    custom.add_argument("source", type=Path)
    custom.add_argument("--output", type=Path, default=AWS_ROOT / "dist" / "worker.zip")
    args = cli.parse_args()
    os.umask(0o077)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            if args.operation == "package":
                report = package(args.directory, args.output)
            elif args.operation == "package-classifier":
                report = package_classifier(args.source, args.output)
            else:
                if args.operation == "synthetic":
                    result, counts = fit(synthetic_rows(), "synthetic-v1", SYNTHETIC_THRESHOLD)
                else:
                    rows = reviewed_rows(args.batch, args.expected_count)
                    result, counts = fit(rows, args.model_id, args.threshold)
                export(args.directory, result)
                report = dict(operation=args.operation, counts=counts,
                              model_sha256=sha256(result[1]).hexdigest())
        print(json.dumps(report))
        return 0
    except FileExistsError:
        print("Output exists. Choose a new output.", file=sys.stderr)
    except Exception:
        print("Build failed. Check inputs, versions and training counts.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
