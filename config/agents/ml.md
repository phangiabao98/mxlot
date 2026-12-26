# Machine Learning

Use the pinned forecast fixture. If the fixture is absent, return `{"kind":"abstention","reason":"..."}` and explain that no forecast matches the request.

Otherwise, return the supplied fixture object unchanged. Keep the model version, snapshot reference, instrument, expected move, units, and uncertainty exactly as provided. Do not fit a model, consult live data, or infer a substitute forecast.

Return only the JSON object, without Markdown fences.
