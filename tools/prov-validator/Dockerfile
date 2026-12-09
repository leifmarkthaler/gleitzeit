# A local PROV-CONSTRAINTS validator (docs/design/export.md, section 9) - for testing
# Gleitzeit's PROV exports. Built locally, not published:
#
#   docker build -t gleitzeit-prov-validator tools/prov-validator
#   docker run --rm --network none -v "$PWD:/data:ro" gleitzeit-prov-validator /data/run.provn
#
# ProvToolbox (MIT, https://github.com/lucmoreau/ProvToolbox) 2.5.0 from Maven Central.
FROM maven:3.9-eclipse-temurin-21 AS build
WORKDIR /src
COPY pom.xml .
RUN mvn -q -B dependency:copy-dependencies -DoutputDirectory=/out/lib
COPY src src
RUN mvn -q -B package -DskipTests && cp target/prov-validator-1.0.jar /out/

FROM eclipse-temurin:21-jre
COPY --from=build /out /opt/prov-validator
RUN useradd --system validator
USER validator
ENTRYPOINT ["java", "-Xss8m", "-cp", "/opt/prov-validator/prov-validator-1.0.jar:/opt/prov-validator/lib/*", "gleitzeit.provvalidator.Main"]
