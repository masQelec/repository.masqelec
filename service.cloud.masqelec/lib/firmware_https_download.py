"""Descargador HTTPS acotado, ejecutado en proceso separado.

Sin Kodi, credenciales, proxies ni dependencias externas.
No instala firmware ni modifica el workspace directamente:
solo escribe el destino exclusivo asignado por el supervisor.
"""

import os
import ssl
import sys
import re
import urllib.request

from urllib.parse import urlsplit


RAW_HOST = "raw.githubusercontent.com"
RELEASE_HOST = "github.com"

ASSET_HOSTS = frozenset({
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
})

MAX_REDIRECTS = 3
CHUNK_BYTES = 64 * 1024
IO_TIMEOUT = 30

MAX_BYTES = 2 * 1024**3 - 1


class DownloadError(RuntimeError):
    pass


def require(condition, reason):

    if not condition:

        raise DownloadError(reason)


def validate_url(url, hosts):

    require(
        isinstance(url, str)
        and url.isascii()
        and 0 < len(url) <= 16384
        and not any(
            ord(char) <= 32 or ord(char) == 127
            for char in url
        )
        and "\\" not in url,
        "INVALID_HTTPS_URL",
    )

    try:

        parsed = urlsplit(url)

        allowed = (
            parsed.scheme == "https"
            and parsed.hostname in hosts
            and parsed.username is None
            and parsed.password is None
            and parsed.port in (None, 443)
            and not parsed.fragment
        )

    except ValueError:

        allowed = False

    require(
        allowed,
        "UNAUTHORIZED_HTTPS_DESTINATION",
    )

    return parsed


def source_kind(url):

    parsed = validate_url(
        url, {RAW_HOST, RELEASE_HOST}
    )

    require(
        not parsed.query,
        "UNEXPECTED_SOURCE_QUERY",
    )

    if parsed.hostname == RAW_HOST:

        pattern = (
            r"/masQelec/cloud\.masqelec/"
            r"([1-9][0-9]*)/firmware/\1/"
            r"(?:Amlogic-ng\.arm|Amlogic-ne\.aarch64)/"
            r"publication\.json"
        )

        require(
            re.fullmatch(pattern, parsed.path),
            "INVALID_METADATA_SOURCE",
        )

        return "metadata"

    pattern = (
        r"/masQelec/cloud\.masqelec/releases/download/"
        r"firmware-([1-9][0-9]*)-(ng|ne)-[0-9]{6,19}/"
        r"CoreELEC-[A-Za-z0-9._-]+\.tar"
    )

    match = re.fullmatch(pattern, parsed.path)

    require(
        match is not None,
        "INVALID_ASSET_SOURCE",
    )

    platform = match.group(2)

    target = (
        "Amlogic-ng.arm"
        if platform == "ng"
        else "Amlogic-ne.aarch64"
    )

    require(
        parsed.path.rsplit("/", 1)[1].startswith(
            "CoreELEC-" + target + "-"
        ),
        "ASSET_PLATFORM_MISMATCH",
    )

    return "package"


class RestrictedRedirects(
    urllib.request.HTTPRedirectHandler
):

    def __init__(self, kind):

        self.kind = kind
        self.count = 0

    def redirect_request(
        self, req, fp, code, msg,
        headers, newurl
    ):

        require(
            self.kind == "package",
            "METADATA_REDIRECT_DENIED",
        )

        require(
            self.count < MAX_REDIRECTS,
            "REDIRECT_LIMIT_EXCEEDED",
        )

        validate_url(newurl, ASSET_HOSTS)

        self.count += 1

        # No reenviar credenciales ni cabeceras
        # proporcionadas por terceros.

        return urllib.request.Request(
            newurl,
            headers={
                "User-Agent": "masQelec-firmware/1",
                "Accept-Encoding": "identity",
            },
            method="GET",
        )


    def http_error_302(self, req, fp, code, msg, headers):
        # No leer el cuerpo de una redireccion, ni siquiera si
        # el servidor declara una longitud pequena.
        try:
            locations = headers.get_all("Location", [])
            require(len(locations) == 1, "INVALID_REDIRECT_LOCATION")
            new = self.redirect_request(
                req, fp, code, msg, headers, locations[0]
            )
        finally:
            fp.close()

        return self.parent.open(new, timeout=req.timeout)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def trusted_context():
    # Usar las rutas compiladas de OpenSSL, no los valores
    # de SSL_CERT_FILE/DIR proporcionados por el entorno.
    require(
        not any(os.environ.get(name) for name in (
            "OPENSSL_CONF", "OPENSSL_CONF_INCLUDE",
            "OPENSSL_MODULES", "OPENSSL_ENGINES",
        )),
        "UNTRUSTED_OPENSSL_ENVIRONMENT",
    )
    paths = ssl.get_default_verify_paths()
    cafile = paths.openssl_cafile
    capath = paths.openssl_capath
    cafile = cafile if cafile and os.path.isfile(cafile) else None
    capath = capath if capath and os.path.isdir(capath) else None
    require(cafile or capath, "SYSTEM_CA_STORE_UNAVAILABLE")

    # SSLContext directo no habilita SSLKEYLOGFILE.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_verify_locations(cafile=cafile, capath=capath)
    return context


def copy_bounded(response, destination, maximum):

    require(
        type(maximum) is int
        and 0 < maximum <= MAX_BYTES,
        "INVALID_DOWNLOAD_LIMIT",
    )

    require(
        response.status == 200,
        "UNEXPECTED_HTTP_STATUS",
    )

    encoding = response.headers.get(
        "Content-Encoding", "identity"
    )

    require(
        encoding.lower().strip() == "identity",
        "UNEXPECTED_CONTENT_ENCODING",
    )

    lengths = response.headers.get_all(
        "Content-Length", []
    )

    require(
        len(lengths) <= 1,
        "AMBIGUOUS_CONTENT_LENGTH",
    )

    declared = None

    if lengths:

        require(
            re.fullmatch(
                r"[0-9]{1,20}", lengths[0]
            ) is not None,
            "INVALID_CONTENT_LENGTH",
        )

        declared = int(lengths[0])

        require(
            0 < declared <= maximum,
            "CONTENT_LENGTH_LIMIT",
        )

    fd = os.open(
        destination,
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | os.O_NOFOLLOW
        | os.O_CLOEXEC,
        0o600,
    )

    total = 0

    with os.fdopen(fd, "wb") as stream:

        while True:

            # Leer como maximo el presupuesto restante
            # mas un byte para detectar exceso.

            remaining = maximum - total

            block = response.read(
                min(
                    CHUNK_BYTES,
                    remaining + 1,
                )
            )

            if not block:

                break

            require(
                len(block) <= remaining,
                "DOWNLOAD_SIZE_LIMIT",
            )

            stream.write(block)

            total += len(block)

        require(
            total > 0,
            "EMPTY_DOWNLOAD",
        )

        if declared is not None:

            require(
                total == declared,
                "INCOMPLETE_DOWNLOAD",
            )

        stream.flush()
        os.fsync(stream.fileno())

    return total


def download(url, destination, maximum):

    kind = source_kind(url)

    require(
        type(maximum) is int
        and 0 < maximum <= MAX_BYTES,
        "INVALID_DOWNLOAD_LIMIT",
    )

    context = trusted_context()

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(
            context=context
        ),
        RestrictedRedirects(kind),
    )

    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "masQelec-firmware/1",
            "Accept-Encoding": "identity",
            "Cache-Control": "no-cache",
        },
        method="GET",
    )

    with opener.open(
        request, timeout=IO_TIMEOUT
    ) as response:

        validate_url(
            response.geturl(),
            {RAW_HOST}
            if kind == "metadata"
            else {RELEASE_HOST, *ASSET_HOSTS},
        )

        return copy_bounded(
            response,
            destination,
            maximum,
        )


def main(argv=None):

    arguments = (
        sys.argv[1:] if argv is None
        else argv
    )

    if len(arguments) != 3:

        return 2

    url, destination, limit = arguments

    try:

        download(
            url,
            destination,
            int(limit),
        )

    except Exception:

        # No imprimir URLs temporales, cabeceras,
        # respuestas remotas ni excepciones sensibles.

        return 1

    return 0


if __name__ == "__main__":

    raise SystemExit(main())
