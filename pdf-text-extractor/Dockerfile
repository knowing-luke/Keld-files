# Official Apify base image for Python Actors (Debian slim, non-root user `myuser`, no browsers).
# Python 3.13 is the version this Actor was tested with.
FROM apify/actor-python:3.13

# Copy only requirements.txt first, so that the dependency layer is cached between builds.
COPY --chown=myuser:myuser requirements.txt ./

RUN echo "Python version:" \
 && python --version \
 && echo "Pip version:" \
 && pip --version \
 && echo "Installing dependencies:" \
 && pip install -r requirements.txt \
 && echo "All installed Python packages:" \
 && pip freeze

# Copy the source code. .dockerignore keeps tests, notes and local storage out of the image.
COPY --chown=myuser:myuser . ./

# Fail the build early if the code does not compile.
RUN python -m compileall -q src/

CMD ["python", "-m", "src"]
