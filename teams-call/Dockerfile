# teams-call: call buttons of the already signed-in Teams web client in a local Firefox, behind a private Unix socket.
# FROM scratch: /opt/malrunar/teams-call and one supervisord fragment. Python with aiohttp and Firefox come from the consumer.
ARG BUILD_IMAGE

FROM ${BUILD_IMAGE} AS xpi
COPY package.py /src/
COPY extension/ /src/extension/
COPY share/ /src/share/
RUN python3 -I /src/package.py /src /out

FROM scratch AS component
COPY --link LICENSE README.md server.py native-host.py package.py /opt/malrunar/teams-call/
COPY --link bin/ /opt/malrunar/teams-call/bin/
COPY --link extension/ /opt/malrunar/teams-call/extension/
COPY --link share/ /opt/malrunar/teams-call/share/
COPY --link docs/ /opt/malrunar/teams-call/docs/
COPY --link --from=xpi /out/teams-call.xpi /opt/malrunar/teams-call/
COPY --link etc/ /etc/
