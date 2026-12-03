"""在 dl 环境中运行 python experiment.py，或加 --quick 检查流程。"""

import argparse
import json
import time
from pathlib import Path

import torch
from torch import nn

ROOT = Path(__file__).resolve().parent
MODELS = {"RNN": nn.RNN, "LSTM": nn.LSTM, "GRU": nn.GRU}
DELAYS = (1, 8, 32, 64, 128, 255)
SEEDS = (11, 23, 37)
LENGTH = 256
BATCH = 16


def samples(n, delay, generator):
    values = torch.randint(2, (n, LENGTH), generator=generator).float() * 2 - 1
    pos = LENGTH - 1 - delay
    # 成对生成样本，保证两类等量；其余位置仍独立采样。
    signs = (torch.randperm(n, generator=generator) % 2).float() * 2 - 1
    values[:, pos] = signs
    marks = torch.zeros_like(values)
    marks[:, pos] = 1
    return torch.stack((values, marks), dim=-1), (signs > 0).long()


class Recall(nn.Module):
    def __init__(self, name, width):
        super().__init__()
        self.core = MODELS[name](2, width, batch_first=True)
        self.readout = nn.Linear(width, 2)

    def forward(self, x):
        states, _ = self.core(x)
        return self.readout(states[:, -1])


def generator(seed):
    return torch.Generator().manual_seed(seed)


@torch.no_grad()
def predict(model, x):
    return torch.cat([model(batch) for batch in x.split(32)])


def diagnostics(model, x):
    # 分段递推以取得真实计算路径上的中间状态及其梯度。
    state = None
    saved = []
    x = x.detach().clone().requires_grad_()
    for t in range(LENGTH):
        _, state = model.core(x[:, t : t + 1], state)
        saved.append(state if isinstance(state, tuple) else (state,))
    logits = model.readout(saved[-1][0][-1])
    with torch.no_grad():
        torch.testing.assert_close(logits, model(x), atol=2e-5, rtol=2e-4)
    nodes = [v for group in saved for v in group]
    gradients = torch.autograd.grad(
        (logits[:, 1] - logits[:, 0]).sum(), [x, *nodes], allow_unused=True
    )
    curves = {"input": gradients[0][:, :, 0].abs().mean(0).tolist()}
    for k, key in enumerate(("hidden", "cell")[: len(saved[0])]):
        grads = gradients[1 + k :: len(saved[0])]
        curves[key] = [
            0.0 if g is None else g.norm(dim=-1).mean().item() for g in grads
        ]
    return curves


def run(name, width, delay, seed, rate, steps, pilot=False, diagnose=False):
    torch.manual_seed(seed)
    model = Recall(name, width)
    opt = torch.optim.Adam(model.parameters(), lr=rate)
    train_rng = generator(10000 + seed)
    xv, yv = samples(256, delay, generator(20000))
    history = []
    curves = {}
    if diagnose:
        curves["initial"] = diagnostics(model, xv[:8])
    start = time.perf_counter()
    for step in range(1, steps + 1):
        x, y = samples(BATCH, delay, train_rng)
        opt.zero_grad()
        loss = nn.functional.cross_entropy(model(x), y)
        loss.backward()
        norm = nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        opt.step()
        if step == 1 or step % 20 == 0 or step == steps:
            logits = predict(model, xv)
            history.append(
                {
                    "step": step,
                    "loss": loss.item(),
                    "norm": norm.item(),
                    "val_loss": nn.functional.cross_entropy(logits, yv).item(),
                    "val_acc": (logits.argmax(1) == yv).float().mean().item(),
                }
            )
    row = {
        "model": name,
        "width": width,
        "delay": delay,
        "seed": seed,
        "lr": rate,
        "steps": steps,
        "params": sum(p.numel() for p in model.parameters()),
        "seconds": time.perf_counter() - start,
        "history": history,
    }
    if pilot:
        return row
    xt, yt = samples(1024, delay, generator(30000))
    pred = predict(model, xt).argmax(1)
    flipped = xt.clone()
    flipped[:, -1 - delay, 0] *= -1
    other = predict(model, flipped).argmax(1)
    row.update(
        acc=(pred == yt).float().mean().item(),
        flip=(pred != other).float().mean().item(),
    )
    if diagnose:
        curves["trained"] = diagnostics(model, xv[:8])
        row["gradients"] = curves
    return row


def main(quick):
    torch.set_num_threads(1)
    steps = 2 if quick else 120
    delays = (1,) if quick else DELAYS
    seeds = (11,) if quick else SEEDS
    path = ROOT / ("quick-results.json" if quick else "results.json")
    results = {
        "torch": str(torch.__version__),
        "length": LENGTH,
        "batch": BATCH,
        "pilots": [],
        "runs": [],
    }
    for name in MODELS:
        # 在短、中间隔上用独立种子选择一个学习率，供该结构的所有间隔共用。
        pilot_delays = (1,) if quick else (1, 32)
        scores = {}
        for rate in (0.001, 0.005):
            trials = [
                run(name, 64, d, 101, rate, steps, pilot=True) for d in pilot_delays
            ]
            scores[rate] = sum(r["history"][-1]["val_loss"] for r in trials)
            results["pilots"].extend(trials)
        rate = min(scores, key=scores.get)
        # 以 64 维 RNN 的参数量为基准，选最接近的门控模型宽度。
        target = sum(p.numel() for p in Recall("RNN", 64).parameters())
        matched = min(
            range(16, 65),
            key=lambda h: abs(
                sum(p.numel() for p in Recall(name, h).parameters()) - target
            ),
        )
        configs = [(64, d) for d in delays]
        if matched != 64 and not quick:
            configs.extend((matched, d) for d in (8, 128))
        for width, d in configs:
            for seed in seeds:
                row = run(
                    name,
                    width,
                    d,
                    seed,
                    rate,
                    steps,
                    diagnose=width == 64 and seed == seeds[0] and (quick or d == 32),
                )
                results["runs"].append(row)
            print(name, width, d, flush=True)
    path.with_suffix(".tmp").write_text(json.dumps(results, separators=(",", ":")))
    path.with_suffix(".tmp").replace(path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true")
    main(parser.parse_args().quick)
