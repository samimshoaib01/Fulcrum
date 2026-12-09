from pathlib import Path


class MiniLMEncoder:
    """Encode text locally with the all-MiniLM-L6-v2 ONNX export."""

    def __init__(self, model_directory: Path) -> None:
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        ort.disable_telemetry_events()
        self._np = np
        self._tokenizer = Tokenizer.from_file(str(model_directory / "tokenizer.json"))
        self._tokenizer.enable_truncation(max_length=256)
        pad_id = self._tokenizer.token_to_id("[PAD]")
        if pad_id is None:
            raise ValueError("The MiniLM tokenizer has no padding token.")
        self._tokenizer.enable_padding(pad_id=pad_id)

        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        self._session = ort.InferenceSession(
            str(model_directory / "onnx" / "model.onnx"),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )

    def encode(self, texts: list[str]) -> list[list[float]]:
        np = self._np
        tokens = self._tokenizer.encode_batch(texts)
        mask = np.asarray([token.attention_mask for token in tokens], dtype=np.int64)
        inputs = {
            "input_ids": np.asarray([token.ids for token in tokens], dtype=np.int64),
            "attention_mask": mask,
            "token_type_ids": np.asarray([token.type_ids for token in tokens], dtype=np.int64),
        }
        token_vectors, = self._session.run(["last_hidden_state"], inputs)

        # Average only non-padding tokens and normalize for cosine scoring.
        weights = mask.astype(token_vectors.dtype)[..., None]
        mean = (token_vectors * weights).sum(axis=1) / weights.sum(axis=1)
        norms = np.linalg.norm(mean, axis=1, keepdims=True)
        return (mean / np.maximum(norms, 1e-12)).tolist()
