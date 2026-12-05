"""Translate a short photo description using a local Argos model."""
import json
from pathlib import Path
import sys


def translate(query, package):
    import ctranslate2
    from opencc import OpenCC
    from sentencepiece import SentencePieceProcessor

    metadata = json.loads((package / "metadata.json").read_text(encoding="utf-8"))
    if (metadata["from_code"], metadata["to_code"]) != ("zh", "en"):
        raise ValueError("本地翻译包的语言方向不正确")
    tokenizer = SentencePieceProcessor(model_file=str(package / "sentencepiece.model"))
    translator = ctranslate2.Translator(str(package / "model"), device="cpu", intra_threads=2)
    normalized = OpenCC("t2s").convert(query)
    tokens = tokenizer.encode(normalized, out_type=str)
    prefix = metadata.get("target_prefix", "")
    result = translator.translate_batch(
        [tokens], target_prefix=[[prefix]] if prefix else None, beam_size=3,
        length_penalty=0.2, replace_unknowns=True, max_input_length=350, max_decoding_length=240,
    )
    return tokenizer.decode(result[0].hypotheses[0]).removeprefix(prefix).strip()


if __name__ == "__main__":
    try:
        query = sys.stdin.buffer.read().decode("utf-8").strip()
        answer = translate(query, Path(sys.argv[1]))
        print(json.dumps({"text": answer}))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}))
        raise SystemExit(1)
