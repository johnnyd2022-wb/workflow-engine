# Pulse, the platform's real-time service. Build from the repo root:
#   docker build -f services/pulse/Dockerfile -t pulse services/pulse
# Configuration is environment only; see services/pulse/README.md.
FROM golang:1.27.4-bookworm AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download && go mod verify
COPY . .
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/pulse ./cmd/pulse

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /out/pulse /pulse
USER nonroot:nonroot
EXPOSE 8090
# /metrics listens on PULSE_METRICS_ADDR (127.0.0.1:9090 by default); publish it only on an internal network.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 CMD ["/pulse", "-healthcheck"]
ENTRYPOINT ["/pulse"]
