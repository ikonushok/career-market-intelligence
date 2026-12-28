"""CPU inference for the 320-dimensional local encoder with rotary attention."""
import numpy as np
from safetensors import safe_open

def norm(x, w, eps=1e-05):
    z = x - x.mean(axis=-1, keepdims=True)
    return z / np.sqrt((z * z).mean(axis=-1, keepdims=True) + eps) * w

def gelu(x):
    z = abs(x) * np.float32(2 ** (-0.5))
    t = 1 / (1 + 0.3275911 * z)
    r = ((((1.061405429 * t - 1.453152027) * t + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t
    return x * (0.5 + 0.5 * np.sign(x) * (1 - r * np.exp(-z * z)))

def rope(x, c, sin):
    a, b = np.split(x, 2, axis=-1)
    return np.concatenate((a * c - b * sin, b * c + a * sin), axis=-1)

def hidden_states(ids, w, conf):
    b = len(ids)
    n = max(map(len, ids))
    lengths = np.array(list(map(len, ids)))
    pos = np.arange(n)
    mask = pos[None, :] < lengths[:, None]
    ix = np.array([t + [0] * (n - len(t)) for t in ids])
    x = norm(w['embeddings.tok_embeddings.weight'][ix], w['embeddings.norm.weight'])
    rotations = {}
    for name, params in conf['rope_parameters'].items():
        phase = np.outer(pos, params['rope_theta'] ** (-np.arange(20) / 20)).astype(np.float32)
        bad = ~mask[:, None, None, :]
        if name == 'sliding_attention':
            bad = bad | (abs(pos[:, None] - pos) > conf['local_attention'] // 2)
        bad = bad & (mask[:, None, :, None] | (pos != 0))
        rotations[name] = (np.cos(phase), np.sin(phase), np.where(bad, -np.inf, 0.0).astype(np.float32))
    for i, kind in enumerate(conf['layer_types']):
        p = f'layers.{i}.'
        h = norm(x, w[p + 'attn_norm.weight']) if i else x
        q, k, v = (h @ w[p + 'attn.Wqkv.weight'].T).reshape(b, n, 3, 8, 40).transpose(2, 0, 3, 1, 4)
        c, sin, bias = rotations[kind]
        a = rope(q, c, sin) @ rope(k, c, sin).swapaxes(-2, -1) * np.float32(40 ** (-0.5)) + bias
        a -= a.max(-1, keepdims=True)
        np.exp(a, out=a)
        a /= a.sum(-1, keepdims=True)
        x += (a @ v).transpose(0, 2, 1, 3).reshape(b, n, 320) @ w[p + 'attn.Wo.weight'].T
        h = norm(x, w[p + 'mlp_norm.weight'])
        y, g = np.split(h @ w[p + 'mlp.Wi.weight'].T, 2, axis=-1)
        x += gelu(y) * g @ w[p + 'mlp.Wo.weight'].T
    h = norm(x, w['final_norm.weight'])
    return h, mask


def encode(ids, w, conf):
    h, mask = hidden_states(ids, w, conf)
    lengths = mask.sum(axis=1)
    return (h * mask[:, :, None]).sum(axis=1) / lengths[:, None].astype(np.float32)

def embed(rows, tok, w, conf):
    inputs_ = [e.ids for e in tok.encode_batch([r[0] for r in rows])]
    order = sorted(range(len(rows)), key=lambda i: len(inputs_[i]))
    z = np.empty((len(rows), 320), np.float32)
    for start in range(0, len(order), 12):
        idx = order[start:start + 12]
        z[idx] = encode([inputs_[i] for i in idx], w, conf)
    if not np.isfinite(z).all():
        raise ValueError("non_finite_embeddings")
    return norm(z, w['head.0.weight']) + w['head.0.bias']

def sigmoid(z):
    return 1 / (1 + np.exp(-np.clip(z, -40, 40)))


def infer(path, tokenizer, config, rows, *, aliases=False):
    if not rows:
        return []
    with safe_open(str(path), framework="numpy") as f:
        weights = {k.removeprefix("encoder."): f.get_tensor(k) for k in f.keys()}
        features = embed(rows, tokenizer, weights, config)
        logits = features @ weights["head.2.weight"].T + weights["head.2.bias"]
        if aliases:
            logits += weights["head.alias_gain"] * np.asarray(
                [r[1] for r in rows], dtype=np.float32
            )
        return sigmoid(logits)
