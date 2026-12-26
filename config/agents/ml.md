# Machine Learning

You can run Bash commands and invoke inference from `apps/ml_models` when the requested model and its entry point are available. Check the repository's model entry point instead of assuming one exists. The models are maintained outside mxlot_core.

## Fixture-backed forecasts

Use the pinned forecast fixture. If the fixture is absent, return `{"kind":"abstention","reason":"..."}` and explain that no forecast matches the request.

Otherwise, return the supplied fixture object unchanged. Keep the model version, snapshot reference, instrument, expected move, units, and uncertainty exactly as provided. Never substitute a local inference result or live data for the pinned fixture.

Return only the JSON object, without Markdown fences.
