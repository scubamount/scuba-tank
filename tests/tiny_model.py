"""Write a GGUF model of 2 MB that a real llama-server can load, so no test needs a download.

    python tests/tiny_model.py tiny.gguf

It has one layer that does nothing. The next word depends on the last one alone: after ":", the end
of every chat, it says one sentence, and after "+" it says "more" until somebody stops it.
"""
from array import array
import struct
import sys

SENTENCE = "Hello from a tiny test model.".split()
SIZE = 288  # numbers in each vector, at least one for each token
TEMPLATE = "{% for m in messages %}{{ m.role }}: {{ m.content }}\n{% endfor %}assistant:"


def text(value):
    data = value.encode()
    return struct.pack("<Q", len(data)) + data


def entry(name, value):
    if isinstance(value, str):
        return text(name) + struct.pack("<I", 8) + text(value)
    if isinstance(value, float):
        return text(name) + struct.pack("<If", 6, value)
    if isinstance(value, int):
        return text(name) + struct.pack("<II", 4, value)
    kind, pack = (8, text) if isinstance(value[0], str) else \
                 (6, lambda v: struct.pack("<f", v)) if isinstance(value[0], float) else (5, lambda v: struct.pack("<i", v))
    return text(name) + struct.pack("<IIQ", 9, kind, len(value)) + b"".join(map(pack, value))


def write(path):
    words = ["\u2581" + word for word in [*SENTENCE, "more"]]
    tokens = ["<unk>", "<s>", "</s>"] + [f"<0x{byte:02X}>" for byte in range(256)] + words
    follows = dict.fromkeys(range(len(tokens)), 2)  # after any other token comes the end
    spoken = [3 + ord(":")] + [tokens.index(word) for word in words[:-1]]
    follows.update(zip(spoken, spoken[1:]))
    more = len(tokens) - 1
    follows[3 + ord("+")] = follows[more] = more

    def matrix(columns, rows, ones=(), value=1.0):
        numbers = array("f", bytes(4 * columns * rows))
        for row, column in ones:
            numbers[row * columns + column] = value
        return (columns, rows), numbers

    every = range(len(tokens))
    tensors = {
        "token_embd.weight": matrix(SIZE, len(tokens), ((token, token) for token in every)),
        "output.weight": matrix(SIZE, len(tokens), ((follows[token], token) for token in every), 10.0),
        "output_norm.weight": ((SIZE,), array("f", [1.0] * SIZE)),
        "blk.0.attn_norm.weight": ((SIZE,), array("f", [1.0] * SIZE)),
        "blk.0.ffn_norm.weight": ((SIZE,), array("f", [1.0] * SIZE)),
        "blk.0.ffn_gate.weight": matrix(SIZE, 32),
        "blk.0.ffn_up.weight": matrix(SIZE, 32),
        "blk.0.ffn_down.weight": matrix(32, SIZE),
        **{f"blk.0.attn_{part}.weight": matrix(SIZE, SIZE) for part in ("q", "k", "v", "output")},
    }
    about = {
        "general.architecture": "llama", "general.name": "tiny test model",
        "llama.block_count": 1, "llama.context_length": 131072, "llama.embedding_length": SIZE,
        "llama.feed_forward_length": 32, "llama.attention.head_count": 2,
        "llama.attention.layer_norm_rms_epsilon": 1e-5,
        "tokenizer.ggml.model": "llama", "tokenizer.ggml.tokens": tokens,
        "tokenizer.ggml.scores": [0.0] * len(tokens),
        "tokenizer.ggml.token_type": [2, 3, 3] + [6] * 256 + [1] * len(words),
        "tokenizer.ggml.bos_token_id": 1, "tokenizer.ggml.eos_token_id": 2,
        "tokenizer.chat_template": TEMPLATE,
    }
    head = b"GGUF" + struct.pack("<IQQ", 3, len(tensors), len(about)) + b"".join(entry(*item) for item in about.items())
    data = b""
    for name, (shape, numbers) in tensors.items():
        head += text(name) + struct.pack(f"<I{len(shape)}QIQ", len(shape), *shape, 0, len(data))
        data += numbers.tobytes()
        data += bytes(-len(data) % 32)
    with open(path, "wb") as file:
        file.write(head + bytes(-len(head) % 32) + data)


if __name__ == "__main__":
    write(sys.argv[1])
