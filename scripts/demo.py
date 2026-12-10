"""Run the practical demonstrations against disposable local state."""

import argparse
from contextlib import ExitStack, contextmanager, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from io import StringIO
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep

import httpx

from start_nodes import ROOT, start_node, stop_node, wait_ready

sys.path.insert(0, str(ROOT))
from blockchain.block import BlockHeader, LightClient, MAX_BLOCK_SIZE
from blockchain.chain import Blockchain, GENESIS_BLOCK
from blockchain.transaction import Transaction, canonical_json
from blockchain.wallet import address_from_public_key, generate_key_pair


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def wallet():
    key, public = generate_key_pair()
    return key, address_from_public_key(public)


def funded():
    key, sender = wallet()
    _, recipient = wallet()
    chain = Blockchain()
    chain.mine(sender, timestamp=10)
    return chain, sender, Transaction.sign(key, recipient, 17, 2, 0), key


def basic(directory):
    chain, sender, tx, _ = funded()
    print(f"Гаманці A={sender}\n        B={tx.recipient}")
    genesis = chain.blocks[0]
    print(f"Початок   height=0 genesis={genesis.hash}")
    check(genesis == Blockchain().blocks[0] == GENESIS_BLOCK, "Різний генезис")
    reward = chain.blocks[1].transactions[0].amount
    print(f"Майнінг   height=1 винагорода={reward} баланс A={chain.balance(sender)}")
    check(reward == chain.balance(sender) == 50, "Помилка першої винагороди")
    accepted = chain.add_transaction(tx)
    print(f"Переказ   сума={tx.amount} комісія={tx.fee} nonce={tx.nonce}\n"
          f"          txid={accepted} мемпул={len(chain.pending_transactions)}")
    check(accepted == tx.txid and chain.pending_transactions == (tx,), "Помилка приймання")
    block = chain.mine(tx.recipient, timestamp=20)
    print("Очікуємо  A=31/nonce 1, B=69/nonce 0 та відновлення з JSON")
    path = directory / "basic.json"
    chain.save(path)
    restored = Blockchain(path)
    restored.validate()
    print(f"Фактично  height={block.header.index} tip={restored.blocks[-1].hash}\n"
          f"          A={restored.account(sender)} B={restored.account(tx.recipient)} "
          f"мемпул={len(restored.pending_transactions)} JSON={path.name} valid=True")
    check(restored.blocks == chain.blocks and block.transactions[1:] == (tx,)
          and tx.txid in restored.confirmed_txids and not chain.pending_transactions
          and restored.account(sender) == (31, 1) and restored.account(tx.recipient) == (69, 0),
          "Підтвердження або відновлений стан не збігаються")


def rejection(operation, expected):
    print(f"Очікуємо  {expected}")
    try:
        operation()
    except ValueError as error:
        print(f"Фактично  {error}")
        check(str(error) == expected, "Інша причина відхилення")
    else:
        raise RuntimeError("Валідатор прийняв тестові дані")


def attacks(directory, number):
    # Feed an isolated snapshot to the same full replay used to open a saved chain.
    chain, sender, tx, key = funded()
    if number in (1, 2):
        chain.add_transaction(tx)
        old = chain.mine(tx.recipient, timestamp=20)
        child = chain.mine(sender, timestamp=30)
        chain.validate()
        records = [b.to_dict() for b in chain.blocks]
        if number == 1:
            transfer = records[2]["transactions"][1]
            transfer["amount"] += 1
            print(f"Валідний ланцюг height=3. У копії на height=2 суму {tx.amount} "
                  f"змінено на {transfer['amount']}. Корінь і хеш збережено.")
            reason = "Block 2: Merkle root does not match the block transactions"
        else:
            changed = replace(old, header=replace(old.header, timestamp=21)).mine()
            changed.verify_pow()
            records[2] = changed.to_dict()
            prefix = Blockchain()
            for block in (chain.blocks[1], changed):
                prefix.add_block(block)
            prefix.validate()
            print(f"У копії блока 2 час 20 → 21, PoW обчислено повторно.\n"
                  f"Старий хеш     {old.hash}\nНовий хеш      {changed.hash}\n"
                  f"previous_hash  {child.header.previous_hash} (блок 3)\n"
                  "Локальний PoW=True, префікс до блока 2 valid=True")
            check(old.hash == child.header.previous_hash != changed.hash, "Зв’язок не змінився")
            reason = "Block 3: Block previous_hash does not match the previous block"
        path = directory / f"fixture-{number}.json"
        path.write_bytes(canonical_json(records))
        rejection(lambda: Blockchain(path), reason)
        chain.validate()
        return

    print(f"Початок   баланс={chain.balance(sender)} наступний nonce={chain.next_nonce(sender)}")
    if number == 3:
        tx.verify()
        invalid = replace(tx, signature="00" * 64)
        print(f"Сума={tx.amount} комісія={tx.fee} nonce={tx.nonce}. Замінено тільки підпис.")
        rejection(invalid.verify, "Invalid transaction signature")
        print("Приймання переказу в мемпул")
        rejection(lambda: chain.add_transaction(invalid), "Invalid transaction signature")
    elif number == 4:
        first, second = (Transaction.sign(key, tx.recipient, 50, 0, n) for n in (0, 1))
        first.verify()
        second.verify()
        chain.add_transaction(first)
        reserved = sum(t.amount + t.fee for t in chain.pending_transactions)
        print(f"Прийнято  сума={first.amount} комісія={first.fee} nonce={first.nonce}\n"
              f"Резерв={reserved} доступно={chain.balance(sender) - reserved}\n"
              f"Другий    сума={second.amount} комісія={second.fee} nonce={second.nonce}")
        rejection(lambda: chain.add_transaction(second), "Insufficient available balance for amount and fee")
        check(chain.pending_transactions == (first,), "Склад мемпулу змінився")
        return
    else:
        chain.add_transaction(tx)
        chain.mine(tx.recipient)
        check(tx.txid in chain.confirmed_txids, "Переказ не підтверджено")
        other = Transaction.sign(key, tx.recipient, tx.amount + 1, tx.fee, tx.nonce)
        check(other.txid != tx.txid, "Очікували інший txid")
        for label, candidate in (("Повтор", tx), ("Інший переказ", other)):
            candidate.verify()
            print(f"{label} txid={candidate.txid}\n"
                  f"nonce={candidate.nonce} очікуваний nonce={chain.next_nonce(sender)}")
            rejection(lambda: chain.add_transaction(candidate), "Stale nonce: confirmed next nonce is 1")
    check(not chain.pending_transactions, "Відхилений переказ потрапив у мемпул")


@contextmanager
def nodes(directory, count):
    # Keep all bindings until we have distinct OS-assigned loopback ports.
    with ExitStack() as bindings:
        sockets = [bindings.enter_context(socket.socket()) for _ in range(count)]
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        ports = [sock.getsockname()[1] for sock in sockets]
    with ExitStack() as stack:
        clients = []
        processes = {}

        def launch(index):
            if index in processes:
                stop_node(processes[index])
            port = ports[index]
            path = directory / f"node{index + 1}.json"
            process = start_node(port, path, [])
            processes[index] = process
            stack.callback(stop_node, process)
            wait_ready(port, process)

        for index, port in enumerate(ports):
            launch(index)
            clients.append(stack.enter_context(httpx.Client(
                base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=15)))
        yield clients, launch


def get(client, route):
    return client.get(route).raise_for_status().json()


def post(client, route, payload=None):
    return client.post(route, json=payload).raise_for_status().json()


def connect(clients):
    for client in clients:
        for peer in clients:
            if client is not peer:
                post(client, "/peers", {"url": str(peer.base_url)})


def eventually(observe, expected):
    deadline = monotonic() + 15
    while True:
        actual = observe()
        if actual == expected:
            return actual
        if monotonic() >= deadline:
            raise RuntimeError(f"Час очікування вичерпано. Отримано {actual!r}, очікували {expected!r}")
        sleep(0.05)


def pool(client):
    return [Transaction.from_dict(t).txid for t in get(client, "/mempool")["transactions"]]


def wait_tip(clients, tip):
    eventually(lambda: [get(c, "/chain")["tip"] for c in clients], [tip] * len(clients))


def common_state(clients, sender, recipient, height, tip, accounts):
    snapshots = [get(c, "/chain") for c in clients]
    check(all(s == snapshots[0] for s in snapshots), "Історії вузлів різняться")
    for c, state in zip(clients, snapshots):
        balances = [get(c, f"/balance/{addr}") for addr in (sender, recipient)]
        observed = [(v["balance"], v["next_nonce"]) for v in balances]
        print(f"  {c.base_url.port} h={state['height']} робота={state['total_work']} "
              f"A={observed[0]} B={observed[1]}\n       tip={state['tip']}")
        check(state["height"] == height and state["tip"] == tip and observed == accounts
              and get(c, "/validate")["valid"] and not pool(c), "Стан вузла не збігається")
    return snapshots[0]


def network(directory, split=False):
    key, sender = wallet()
    _, recipient = wallet()
    tx = Transaction.sign(key, recipient, 17, 2, 0)
    with nodes(directory, 3) as (clients, restart):
        a, b, c = clients
        pids = [get(node, "/validate")["pid"] for node in clients]
        check(len(set(pids)) == 3, "Очікували три незалежні PID")
        wait_tip(clients, GENESIS_BLOCK.hash)
        print(f"Початок   спільний генезис={GENESIS_BLOCK.hash}")
        for i, (node, pid) in enumerate(zip(clients, pids), 1):
            path = directory / f"node{i}.json"
            check(Blockchain(path).blocks == (GENESIS_BLOCK,) and path.is_file(), "Помилка файла вузла")
            print(f"  вузол {i} порт={node.base_url.port} PID={pid} файл={path.name}")
        connect(clients[:2] if split else clients)
        initial = post(a, "/mine", {"recipient": sender})["hash"]
        if split:
            post(c, "/peers", {"url": str(a.base_url)})
            check(post(c, "/sync")["tip"] == initial, "Помилка початкової синхронізації")
        wait_tip(clients, initial)
        print(f"Спільна висота 1, баланс A=50, tip={initial}")
        check(all(get(n, f"/balance/{sender}")["balance"] == 50 for n in clients), "Помилка фінансування")
        if split:
            restart(2)
            print("Вузол 3 перезапущено без сусідів. Вузли 1 і 2 з’єднані між собою.")
        submitter = c if split else a
        check(post(submitter, "/transactions", tx.to_dict())["txid"] == tx.txid, "Інший txid")
        print(f"Підписаний переказ txid={tx.txid}")
        if split:
            check([pool(n) for n in clients] == [[], [], [tx.txid]], "Порушена ізоляція")
            lost = post(c, "/mine", {"recipient": recipient})
            post(a, "/mine", {"recipient": sender})
            winner = post(a, "/mine", {"recipient": sender})
            wait_tip([b], winner["hash"])
            short, long = (get(n, "/chain") for n in (c, a))
            check(lost["transactions"][1:] == [tx.to_dict()] and not pool(c)
                  and short["blocks"][:2] == long["blocks"][:2]
                  and short["blocks"][2] != long["blocks"][2]
                  and all(tx.to_dict() not in blk["transactions"] for blk in long["blocks"])
                  and short["total_work"] < long["total_work"], "Гілки не відповідають сценарію")
            print(f"У блоці {lost['header']['index']} ізольованої гілки підтверджено "
                  f"txid={Transaction.from_dict(lost['transactions'][1]).txid}")
            for label, n, s in (("Ізольована", c, short), ("Спільна", a, long)):
                valid = get(n, "/validate")["valid"]
                print(f"{label} h={s['height']} робота={s['total_work']} valid={valid}\n  tip={s['tip']}")
                check(valid, "Невалідна гілка")
            print("Очікуємо  вибір більшої роботи, повернення й підтвердження того самого txid")
            for peer in (a, b):
                post(c, "/peers", {"url": str(peer.base_url)})
            sync = post(c, "/sync")
            print(f"Синхронізація replaced={sync['replaced']} відновлено={sync['restored_txids']}")
            check(sync["replaced"] and sync["tip"] == long["tip"] and not sync["errors"]
                  and sync["restored_txids"] == [tx.txid], "Помилка вибору або відновлення")
            wait_tip(clients, long["tip"])
            connect(clients)
        else:
            print("Очікуємо  один txid у трьох мемпулах, підтвердження вузлом 2 і відновлення з JSON")
        pools = eventually(lambda: [pool(n) for n in clients], [[tx.txid]] * 3)
        print(f"Мемпули   кількість за вузлами={[len(p) for p in pools]}, txid збігається")
        block = post(b, "/mine", {"recipient": recipient})
        check(block["transactions"][1:] == [tx.to_dict()], "Блок не підтвердив переказ")
        print(f"Вузол 2 підтвердив txid={Transaction.from_dict(block['transactions'][1]).txid}")
        wait_tip(clients, block["hash"])
        height, accounts = (4, [(131, 1), (69, 0)]) if split else (2, [(31, 1), (69, 0)])
        print("Фактичний стан трьох вузлів (баланс, наступний nonce)")
        state = common_state(clients, sender, recipient, height, block["hash"], accounts)
        if not split:
            restart(2)
            new_pid = get(c, "/validate")["pid"]
            print(f"Перезапуск вузла 3  PID={pids[2]} → {new_pid}, файл=node3.json")
            check(get(c, "/chain") == state and new_pid != pids[2], "Помилка перезапуску")
            common_state([c], sender, recipient, height, block["hash"], accounts)


def merkle(directory):
    key, sender = wallet()
    _, recipient = wallet()
    with nodes(directory, 1) as (clients, _):
        node = clients[0]
        print(f"Початок   height={get(node, '/chain')['height']}")
        post(node, "/mine", {"recipient": sender})
        for nonce in (0, 1):
            tx = Transaction.sign(key, recipient, 5, 1, nonce)
            post(node, "/transactions", tx.to_dict())
        block = post(node, "/mine", {"recipient": recipient})
        height = block["header"]["index"]
        light = LightClient(get(node, "/headers")["headers"])
        bundle = get(node, f"/blocks/{height}/proof/{tx.txid}")
        proof = bundle["proof"]
        print(f"Запит доказу  height={height} txid={tx.txid}\n"
              f"Корінь Меркла {light.headers[height].merkle_root}\n"
              f"Лист index={proof['index']} із {proof['leaf_count']}")
        for step in proof["path"]:
            print(f"  {step['side']:5} {step['hash']}")
        changed = deepcopy(bundle)
        sibling = changed["proof"]["path"][0]
        sibling["hash"] = f"{int(sibling['hash'], 16) ^ 1:064x}"
        valid, invalid = light.verify_inclusion(**bundle), light.verify_inclusion(**changed)
        print("Очікуємо  прийняття вихідного доказу й відхилення після зміни одного біта")
        print(f"Фактично  valid={valid} changed_valid={invalid} "
              f"заголовків={len(light.headers)} тип={type(light.headers[0]).__name__}")
        check(valid and not invalid and bundle["txid"] == tx.txid
              and bundle["block_hash"] == block["hash"] == light.headers[height].hash
              and all(isinstance(h, BlockHeader) and not hasattr(h, "transactions") for h in light.headers),
              "Неправильний доказ або вміст легкого клієнта")


def fees(_directory):
    chain = Blockchain()
    key_a, a = wallet()
    key_b, b = wallet()
    _, recipient = wallet()
    for miner in (a, a, a, b, b):
        chain.mine(miner)
    transfers_a = [Transaction.sign(key_a, recipient, 1, 1 if n == 0 else 4, n) for n in range(23)]
    transfers_b = [Transaction.sign(key_b, recipient, 1, 2, n) for n in range(23)]
    for left, right in zip(transfers_a, transfers_b):
        chain.add_transaction(left)
        chain.add_transaction(right)
    pending = chain.pending_transactions
    print(f"Початок   мемпул={len(pending)} ліміт={MAX_BLOCK_SIZE} байти\n"
          "У черзі   A nonce=0 fee=1, A nonce=1–22 fee=4, B nonce=0–22 fee=2\n"
          "Очікуємо  спершу B. Комісія A1 вища, але до включення A0 його nonce недоступний.")
    expected = transfers_b + transfers_a
    for index in (1, 2):
        block = chain.mine(recipient)
        selected = block.transactions[1:]
        remaining = chain.pending_transactions
        total_fee = sum(t.fee for t in selected)
        print(f"Блок {index}    height={block.header.index} розмір={block.size}/{MAX_BLOCK_SIZE} "
              f"включено={len(selected)} комісії={total_fee} винагорода={block.transactions[0].amount} "
              f"залишок={len(remaining)}")
        print("Послідовність (гаманець:nonce/fee)")
        labels = [f"{'A' if t.sender == a else 'B'}:{t.nonce}/{t.fee}" for t in selected]
        for start in range(0, len(labels), 10):
            print("  " + " ".join(labels[start:start + 10]))
        check(selected and list(selected) == expected[:len(selected)]
              and block.size <= MAX_BLOCK_SIZE and block.transactions[0].amount == 50 + total_fee,
              "Неправильний відбір, розмір або винагорода")
        expected = expected[len(selected):]
        check(set(remaining) == set(expected), "Черга втратила переказ")
        if index == 1:
            check(remaining and block.size + len(remaining[0].to_json()) > MAX_BLOCK_SIZE,
                  "Ліміт не пояснює залишок")
    chain.validate()
    check(not expected and all(t.txid in chain.confirmed_txids for t in pending), "Є непідтверджені перекази")


ATTACKS = ("Зміна суми в історії", "Перевірка зв’язку після нового PoW", "Некоректний підпис",
           "Подвійна витрата", "Повтор підтвердженого переказу")
SCENARIOS = {
    "basic": ("Гаманці, переказ і відновлення", basic),
    "attacks": ("Перевірки захисту", attacks),
    "network": ("Синхронізація трьох вузлів", network),
    "fork": ("Розв’язання розгалуження", lambda d: network(d, split=True)),
    "merkle": ("Доказ Меркла за заголовками", merkle),
    "fees": ("Ліміт блока та пріоритет комісій", fees),
}


def run(name, number=None):
    title, scenario = SCENARIOS[name]
    if number:
        title = f"Перевірка {number} — {ATTACKS[number - 1]}"
    # Keep server lifecycle messages separate from the contiguous screenshot text.
    output = StringIO()
    passed = False
    try:
        with TemporaryDirectory(prefix="pz1-demo-", dir=ROOT) as folder, redirect_stdout(output):
            if number:
                scenario(Path(folder), number)
            else:
                scenario(Path(folder))
        passed = True
    except (ValueError, OSError, RuntimeError, httpx.HTTPError, LookupError) as error:
        print(error, file=output)
    finally:
        print(f"\n[{name}] {title}\n{output.getvalue()}{'PASS' if passed else 'FAIL'}", flush=True)
    return passed


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Демонстрації практичної роботи № 1")
    parser.add_argument("mode", choices=[*SCENARIOS, "all"])
    parser.add_argument("--attack", type=int, choices=range(1, 6), help="номер окремої перевірки")
    args = parser.parse_args()
    if args.attack is not None and args.mode != "attacks":
        parser.error("--attack застосовується до режиму attacks")
    passed = True
    for name in SCENARIOS if args.mode == "all" else [args.mode]:
        numbers = [None]
        if name == "attacks":
            numbers = [args.attack] if args.attack else range(1, 6)
        for number in numbers:
            if not run(name, number):
                passed = False
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
