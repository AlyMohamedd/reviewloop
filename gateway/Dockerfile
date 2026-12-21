# Keep the Go version in step with the "go" line in go.mod.
FROM golang:1.26-alpine AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY *.go ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/gateway .

# Alpine rather than scratch so the compose health check can use wget.
FROM alpine:3.25
COPY --from=build /out/gateway /usr/local/bin/gateway
# Security fixes published since the base image was built (ticket M3-06).
RUN apk upgrade --no-cache
USER 10001:10001
EXPOSE 8080 9100
ENTRYPOINT ["gateway"]
