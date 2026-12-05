"""Process entry point for the optional offline EmbeddingGemma 2 runtime."""
import base64
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys


def main(weights, tokens):
    sys.stdin.reconfigure(encoding="utf-8")
    output = sys.stdout
    try:
        with redirect_stdout(sys.stderr):
            from PIL import Image
            import torch
            from sentence_transformers import SentenceTransformer

            cuda = torch.cuda.is_available() and torch.cuda.is_bf16_supported()
            model = SentenceTransformer(
                str(Path(weights)), device="cuda" if cuda else "cpu", local_files_only=True,
                config_kwargs={"audio_config": None},
                model_kwargs={"dtype": torch.bfloat16 if cuda else torch.float32, "use_safetensors": True},
            )
        print(json.dumps({"ready": True}), file=output, flush=True)
        for line in sys.stdin:
            payload = json.loads(line)
            options = {"normalize_embeddings": True, "show_progress_bar": False}
            with redirect_stdout(sys.stderr):
                if "query" in payload:
                    vectors = model.encode([payload["query"]], prompt_name="SearchQuery", **options)
                else:
                    data = []
                    for encoded in payload["images"]:
                        with Image.open(io.BytesIO(base64.b64decode(encoded))) as image:
                            data.append({"image": image.convert("RGB")})
                    vectors = model.encode(
                        data, processing_kwargs={"image": {"max_soft_tokens": tokens}}, **options)
            print(json.dumps({"vectors": vectors.tolist()}, allow_nan=False), file=output, flush=True)
    except Exception as exc:
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=True), file=output, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1], int(sys.argv[2])))
