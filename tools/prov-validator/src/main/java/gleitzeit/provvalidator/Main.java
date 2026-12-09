package gleitzeit.provvalidator;

import java.io.PrintStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;

import org.openprovenance.prov.model.Document;
import org.openprovenance.prov.model.QualifiedName;
import org.openprovenance.prov.validation.Config;
import org.openprovenance.prov.validation.ObjectMaker;
import org.openprovenance.prov.validation.Unknown;
import org.openprovenance.prov.validation.Validate;
import org.openprovenance.prov.validation.VarQName;
import org.openprovenance.prov.validation.report.ValidationReport;

/**
 * PROV-CONSTRAINTS validation of a PROV-N document with ProvToolbox's validator.
 *
 *   prov-validate FILE.provn  ->  a JSON verdict on stdout
 *
 * Exit code: 0 valid, 1 invalid, 2 error (unreadable, a crash). Invalid: a
 * strict cycle in the event ordering, a failed merge (uniqueness), a type
 * overlap (impossibility), malformed statements. Simultaneous events
 * (non-strict cycles) are warnings.
 */
public class Main {

    /** As the validator's own tests (ValidationObjectMaker, ProvToolbox 2.5.0). */
    static class Maker implements ObjectMaker {
        public VarQName makeVarQName(String ns, String local, String prefix) { return new V(ns, local, prefix); }
        public VarQName makeVarQName(QualifiedName q) { return new V(q.getNamespaceURI(), q.getLocalPart(), q.getPrefix()); }
        public Unknown makeUnknown(String ns, String prefix) { return new U(ns, prefix); }
        static class V extends org.openprovenance.prov.scala.mutable.QualifiedName implements VarQName {
            V(String ns, String local, String prefix) { super(ns, local, prefix); }
        }
        static class U extends org.openprovenance.prov.scala.mutable.QualifiedName implements Unknown {
            U(String ns, String prefix) { super(ns, "UNKOWN", prefix); }
        }
    }

    static String q(String s) {
        StringBuilder b = new StringBuilder("\"");
        for (char c : String.valueOf(s).toCharArray()) {
            if (c == '"' || c == '\\') b.append('\\').append(c);
            else if (c < 0x20) b.append(String.format("\\u%04x", (int) c));
            else b.append(c);
        }
        return b.append('"').toString();
    }

    static <T> int n(List<T> l) { return l == null ? 0 : l.size(); }

    public static void main(String[] args) {
        PrintStream out = new PrintStream(System.out, true, StandardCharsets.UTF_8);
        if (args.length != 1) {
            out.println("{\"outcome\": \"error\", \"error\": \"usage: prov-validate FILE.provn\"}");
            System.exit(2);
        }
        try {
            org.openprovenance.prov.scala.mutable.ProvFactory pf = new org.openprovenance.prov.scala.mutable.ProvFactory();
            Document doc = pf.newDocument(org.openprovenance.prov.scala.immutable.Parser.readDocument(args[0]));
            ValidationReport r = new Validate(Config.newYesToAllConfig(pf, new Maker())).validate(doc);
            int cycles = n(r.getCycle()), merges = n(r.getFailedMerge()), overlaps = n(r.getTypeOverlap());
            int malformed = r.getMalformedStatements() == null ? 0 : n(r.getMalformedStatements().getStatement());
            int simultaneous = n(r.getNonStrictCycle()), mismatch = n(r.getQualifiedNameMismatch());
            List<String> problems = new ArrayList<>();
            if (cycles > 0) problems.add(cycles + " strict cycle(s) in the event ordering");
            if (merges > 0) problems.add(merges + " failed merge(s) - a uniqueness constraint");
            if (overlaps > 0) problems.add(overlaps + " type overlap(s) - an impossibility constraint");
            if (malformed > 0) problems.add(malformed + " malformed statement(s)");
            boolean valid = problems.isEmpty();
            StringBuilder j = new StringBuilder("{");
            j.append("\"outcome\": ").append(q(valid ? "valid" : "invalid"));
            j.append(", \"validator\": ").append(q(Validate.longVersion));
            j.append(", \"strict_cycles\": ").append(cycles);
            j.append(", \"failed_merges\": ").append(merges);
            j.append(", \"type_overlaps\": ").append(overlaps);
            j.append(", \"malformed_statements\": ").append(malformed);
            j.append(", \"simultaneous_events\": ").append(simultaneous);
            j.append(", \"qualified_name_mismatches\": ").append(mismatch);
            j.append(", \"problems\": [");
            for (int i = 0; i < problems.size(); i++) j.append(i > 0 ? ", " : "").append(q(problems.get(i)));
            j.append("]}");
            out.println(j);
            System.exit(valid ? 0 : 1);
        } catch (Throwable e) {
            out.println("{\"outcome\": \"error\", \"error\": " + q(e.getClass().getName() + ": " + e.getMessage()) + "}");
            System.exit(2);
        }
    }
}
