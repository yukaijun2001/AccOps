FROM postgres:17-alpine
LABEL com.accops.project="accops"
COPY --chmod=755 docker/postgres-entrypoint.sh /usr/local/bin/accops-postgres
COPY --chmod=755 docker/postgres-init.sh /docker-entrypoint-initdb.d/01-accops.sh
ENTRYPOINT ["accops-postgres"]
CMD ["postgres"]
