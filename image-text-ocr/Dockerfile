# Official Apify base image for Python Actors (built on python:3.13-slim-trixie, i.e. Debian 13).
FROM apify/actor-python:3.13

# The base image runs as the non-root user "myuser"; installing system packages needs root.
USER root

# Tesseract OCR (5.5.0 in Debian 13 "trixie") plus the language data this Actor offers:
# English, Spanish, French, German, Italian, Portuguese, and "osd" for orientation detection (auto-rotate).
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    tesseract-ocr-eng \
    tesseract-ocr-osd \
    tesseract-ocr-spa \
    tesseract-ocr-fra \
    tesseract-ocr-deu \
    tesseract-ocr-ita \
    tesseract-ocr-por \
 && rm -rf /var/lib/apt/lists/* \
 && echo "Tesseract version:" \
 && tesseract --version \
 && tesseract --list-langs

USER myuser

# Copy just requirements.txt first, so the dependency layer is cached between builds.
COPY --chown=myuser:myuser requirements.txt ./

RUN echo "Python version:" \
 && python --version \
 && echo "Pip version:" \
 && pip --version \
 && echo "Installing dependencies:" \
 && pip install -r requirements.txt \
 && echo "All installed Python packages:" \
 && pip freeze

# Copy the source code.
COPY --chown=myuser:myuser . ./

# Fail the build early if the code does not compile.
RUN python -m compileall -q src/

CMD ["python", "-m", "src"]
