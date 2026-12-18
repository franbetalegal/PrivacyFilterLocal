"""Experimental CPU-only local attention. The vendored model stays intact."""
import os

_original = None


def install():
    global _original
    from opf._model import model
    if (_original is not None or os.getenv("PF_TILED_ATTENTION") != "1"
            or os.getenv("OPF_ATTN_LOW_PRECISION", "0") != "0"):
        return
    _original = model.sdpa
    model.sdpa = tiled_attention


def tiled_attention(Q, K, V, S, sm_scale, sliding_window, *, attention_mask,
                    bidirectional_context, bidirectional_left_context, bidirectional_right_context):
    # Reuse a single K/V window across 32 queries. Mask each query to
    # precisely its configured neighbourhood, retaining the learned sink.
    import math
    import torch
    import torch.nn.functional as F

    b, t, h, g, d = Q.shape
    left, right = bidirectional_left_context, bidirectional_right_context
    if not (Q.device.type == "cpu" and b == 1 and t >= 32 and bidirectional_context and attention_mask is not None
            and attention_mask.all() and sliding_window == left + right + 1):
        return _original(
            Q, K, V, S, sm_scale, sliding_window, attention_mask=attention_mask,
            bidirectional_context=bidirectional_context,
            bidirectional_left_context=left, bidirectional_right_context=right,
        )
    tile = 32
    n = (t + tile - 1) // tile
    end = n * tile - t
    width = left + right + tile
    q = F.pad(Q, (0, 0, 0, 0, 0, 0, 0, end)).view(b, n, tile, h, g, d)
    q = q.transpose(2, 3).reshape(b * n * h, tile * g, d)

    def windows(z):
        padded = F.pad(z, (0, 0, 0, 0, left, right + end))
        return padded.unfold(1, width, tile).permute(0, 1, 2, 4, 3).reshape(b * n * h, width, d)

    scores = torch.bmm(q, windows(K).transpose(1, 2)).view(b, n, h, tile, g, width).float()
    scores *= sm_scale
    ix = torch.arange(width)[None, :] - torch.arange(tile)[:, None]
    valid = (ix >= 0) & (ix <= left + right)
    mask = F.pad(attention_mask, (left, right + end), value=False).unfold(1, width, tile)
    scores.masked_fill_(~(valid[None, None, None, :, None, :] & mask[:, :, None, None, None, :]), -float("inf"))
    sink = (S * math.log(2.)).view(1, 1, h, 1, g, 1).expand(b, n, h, tile, g, 1)
    weights = torch.softmax(torch.cat([scores, sink], dim=-1), dim=-1)[..., :-1].to(V.dtype)
    result = torch.bmm(weights.reshape(b * n * h, tile * g, width), windows(V))
    return result.view(b, n, h, tile, g, d).transpose(2, 3).reshape(b, n * tile, -1)[:, :t]
