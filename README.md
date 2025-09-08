Erstellt ein Langfuse-Dataset aus E-Mail-Paaren:
(input = E-Mail, expected_output = Antwort von a@b.de)

- Liest .eml aus einem Verzeichnis (rekursiv).
- Threading via Message-ID / In-Reply-To / References.
- Body-Aufbereitung: immer Markdown (markdownify), egal ob Plaintext oder HTML.
- Erstellt Dataset (falls nicht vorhanden) und fügt Items hinzu.

Als erstes die `.env.example` in `.env` kopieren und anpassen.
Dann kann das Skript so ausgeführt werden:

```
  uv run main.py \
    --eml-dir .data \
    --dataset "support-inbox-md" \
    --agent a@b.de
```