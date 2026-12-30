"""The v2 upload route. Serve with weft examples.benchmark:app."""

from hashlib import sha256

from wred import App

from wred_multipart import FormData, multipart

app = App()


@app.route("/upload", methods=["POST"])
@multipart()
async def upload(request, form: FormData):
    files = form.getfiles("file")
    if len(files) != 1:
        return b"", [], 400

    digest = sha256()
    first = last = None
    async for chunk in files[0].chunks():
        if first is None:
            first = chunk[0]
        last = chunk[-1]
        digest.update(chunk)
    return {"first_byte": first, "last_byte": last, "checksum": digest.hexdigest()}
