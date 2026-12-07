Stand-ins for the libraries the original app imports that can't run in the browser (Pyodide): the OpenAI client and
the local emotion model. Each keeps the names and the small part of the interface the app uses, and calls
handler.py (through ./api) instead. `backend.py` does the HTTP calls.
