"""Repack verified MLX affine INT4 linear layers for the PyTorch 2.8 MPS kernels."""

import mlx.core as mx
import numpy as np
import torch


class PackedLinear(torch.nn.Module):
    def __init__(self, layer):
        super().__init__()
        if not isinstance(layer, torch.nn.Linear) or layer.bias is not None:
            raise ValueError("Expected a bias-free language projection")
        n, k = layer.weight.shape
        if n % 8 or k % 128:
            raise ValueError("Unsupported packed projection dimensions")
        self.in_features = k
        self.out_features = n
        self.register_buffer(
            "weight",
            torch.empty((n // 8, k // 128, 32, 4), device="meta", dtype=torch.int32),
        )
        self.register_buffer(
            "params", torch.empty((k // 64, n, 2), device="meta", dtype=torch.bfloat16)
        )

    def forward(self, x):
        y = torch._weight_int4pack_mm(
            x.reshape(-1, self.in_features).contiguous(), self.weight, 64, self.params
        )
        return y.reshape(*x.shape[:-1], self.out_features)


def repack(value, scales, biases):
    # MLX stores the first nibble low. MPS expects it high and evaluates
    # (q - 8) * scale + zero instead of q * scale + bias.
    raw = np.array(value.view(mx.uint8))
    pairs = torch.from_numpy((raw << 4) | (raw >> 4)).to("mps")
    packed = torch._convert_weight_to_int4pack(pairs, 8)
    zero = biases.astype(mx.float32) + 8 * scales.astype(mx.float32)
    params = mx.stack((scales, zero), axis=-1).transpose(1, 0, 2).astype(mx.bfloat16)
    data = torch.from_numpy(np.array(params.view(mx.uint16), copy=True)).view(
        torch.bfloat16
    )
    return packed, data.contiguous().to("mps")
