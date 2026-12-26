# Official Apify base image for Python Actors (see
# https://docs.apify.com/actors/development/actor-definition/dockerfile).
FROM apify/actor-python:3.13

# One malloc arena for all threads: keeps the memory use of image conversions close to
# what they really need (the code sets the same option itself; this covers start-up too).
ENV MALLOC_ARENA_MAX=1

# Copy only requirements.txt first so the dependency layer is cached
# when just the source code changes.
COPY --chown=myuser:myuser requirements.txt ./

RUN echo "Python version:" \
 && python --version \
 && echo "Pip version:" \
 && pip --version \
 && echo "Installing dependencies:" \
 && pip install --no-cache-dir -r requirements.txt \
 && echo "All installed Python packages:" \
 && pip freeze

# The input schema offers AVIF. Fail the build, not a user's run, if the
# pinned Pillow wheel ever lacks one of the codecs the Actor relies on.
RUN python -c "from PIL import features; missing = [n for n in ('jpg', 'zlib', 'webp', 'avif', 'littlecms2') if not features.check(n)]; assert not missing, f'Pillow build lacks: {missing}'; print('Pillow codecs OK')"

# Copy the rest of the source code.
COPY --chown=myuser:myuser . ./

# Make sure the code at least compiles.
RUN python -m compileall -q src/

CMD ["python", "-m", "src"]
