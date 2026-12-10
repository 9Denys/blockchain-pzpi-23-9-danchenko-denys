"""Measure the project's Proof of Work and save the measured distribution."""

import csv
import os
import platform
import statistics
import sys
from pathlib import Path
from time import perf_counter_ns

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from blockchain.block import Block
from blockchain.chain import GENESIS_BLOCK
from blockchain.transaction import CoinbaseTransaction


DIFFICULTIES = (1, 2, 3, 4)
RUNS = 50
BASE_TIME = 1_700_000_000


def candidate(difficulty, run):
    return Block.create(
        index=1,
        timestamp=BASE_TIME + 100 * difficulty + run,
        previous_hash=GENESIS_BLOCK.hash,
        transactions=(CoinbaseTransaction.for_block("01" * 32, 1, ()),),
        difficulty=difficulty,
    )


def measure():
    candidate(1, 0).mine()
    rows = []
    for run in range(1, RUNS + 1):
        for difficulty in DIFFICULTIES:
            block = candidate(difficulty, run)
            start = perf_counter_ns()
            mined = block.mine()
            elapsed = (perf_counter_ns() - start) / 1_000_000_000
            mined.verify_pow()
            if block.header.nonce != 0 or elapsed <= 0:
                raise RuntimeError("Неочікуваний початковий nonce або час вимірювання")
            # Block.mine tries each nonce from zero through the successful nonce.
            rows.append(dict(difficulty=difficulty, run=run, elapsed_seconds=elapsed,
                             attempts=mined.header.nonce + 1, nonce=mined.header.nonce,
                             block_hash=mined.hash, valid_pow=True))
    return rows


def summarize(rows):
    result = []
    for difficulty in DIFFICULTIES:
        group = [row for row in rows if row["difficulty"] == difficulty]
        times = [row["elapsed_seconds"] for row in group]
        attempts = [row["attempts"] for row in group]
        mean = statistics.mean(times)
        result.append(dict(
            difficulty=difficulty, count=len(group), mean_seconds=mean,
            median_seconds=statistics.median(times), min_seconds=min(times),
            max_seconds=max(times), stdev_seconds=statistics.stdev(times),
            mean_attempts=statistics.mean(attempts),
            hashes_per_second=sum(attempts) / sum(times),
            expected_attempts=16**difficulty,
            mean_time_ratio=mean / result[-1]["mean_seconds"] if result else "",
        ))
    return result


def write_csv(path, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def plot(summary, path):
    figure = Figure(figsize=(8, 5), dpi=300, facecolor="white", layout="constrained")
    FigureCanvasAgg(figure)
    axes = figure.subplots()
    difficulty = [row["difficulty"] for row in summary]
    means = [row["mean_seconds"] for row in summary]
    spread = (
        [row["mean_seconds"] - row["min_seconds"] for row in summary],
        [row["max_seconds"] - row["mean_seconds"] for row in summary],
    )
    axes.set_yscale("log")
    axes.errorbar(difficulty, means, yerr=spread, color="#194e80", marker="o", capsize=5,
                  label="Середнє та діапазон мінімум–максимум")
    axes.set_xticks(difficulty)
    axes.set_xlabel("Складність Proof of Work")
    axes.set_ylabel("Середній час майнінгу, с")
    axes.set_title("Час майнінгу залежно від складності")
    axes.grid(axis="y", which="major", alpha=0.35)
    axes.legend(loc="upper left")
    figure.savefig(path)


def cpu_model():
    if sys.platform == "win32":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
                return winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()
        except OSError:
            return "модель недоступна"
    return platform.processor() or "модель недоступна"


def report(summary):
    lines = [
        "PZ1-08 — час майнінгу Proof of Work",
        f"ОС — {platform.platform()}",
        f"Процесор — {cpu_model()}",
        f"Логічні процесори — {os.cpu_count()}",
        f"Python — {platform.python_version()} ({platform.python_implementation()})",
        "Хешування — SHA-256 від канонічного JSON заголовка",
        f"Вимірювання — {len(summary) * RUNS} послідовних запусків, по {RUNS} на рівень.",
        f"Шаблон — timestamp={BASE_TIME}+100*d+run, index=1, спільний попередній хеш, "
        "одна coinbase, nonce=0. Один прогрів поза вибіркою.",
        "Таймер perf_counter_ns охоплює Block.mine() зі штатними перевірками методу.",
        "Швидкість — сумарні спроби пошуку, поділені на сумарний час рівня.",
        "Усі знайдені PoW перевірено після вимірювання, без вилучення замірів.",
        "",
        "d | n | середнє (с) | медіана (с) | мін. (с) | макс. (с) | SD (с) | спроби | хеш/с | 16^d",
    ]
    for row in summary:
        lines.append(
            "{difficulty} | {count} | {mean_seconds:.8f} | {median_seconds:.8f} | "
            "{min_seconds:.8f} | {max_seconds:.8f} | {stdev_seconds:.8f} | "
            "{mean_attempts:.2f} | {hashes_per_second:.0f} | {expected_attempts}".format(**row)
        )
    ratios = ", ".join(f"{row['difficulty'] - 1}→{row['difficulty']} — {row['mean_time_ratio']:.2f}×"
                       for row in summary[1:])
    overall = summary[-1]["mean_seconds"] / summary[0]["mean_seconds"]
    increasing = all(row["mean_time_ratio"] > 1 for row in summary[1:])
    trend = ("Середнє зросло на кожному кроці, що узгоджується з напрямком теоретичної залежності."
             if increasing else "Середнє зросло не на кожному кроці цієї вибірки.")
    lines.extend([
        "",
        f"Зміна середнього часу — {ratios}. Відношення d=4 до d=1 — {overall:.2f}×.",
        "Теорія дає 16× для очікуваної кількості спроб на крок і 4096× від d=1 до d=4.",
        trend,
        "PoW має випадкову кількість спроб. У таблиці наведено вибіркове SD і межі розкиду.",
        "Відхилення можуть пояснюватися скінченною вибіркою та витратами Python на підготовку "
        "всередині mine(), серіалізацію і хешування. Постійні витрати особливо помітні на d=1.",
        "Оцінку отримано на одному комп’ютері в одному процесі. На короткі заміри також "
        "можуть впливати планувальник ОС і зміна частоти процесора.",
    ])
    return "\n".join(lines)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    rows = measure()
    summary = summarize(rows)
    output = ROOT / "results"
    output.mkdir(exist_ok=True)
    write_csv(output / "benchmark.csv", rows)
    write_csv(output / "benchmark_summary.csv", summary)
    plot(summary, output / "mining_time.png")
    message = report(summary)
    (output / "benchmark.txt").write_text(message + "\n", encoding="utf-8")
    print(message)


if __name__ == "__main__":
    main()
