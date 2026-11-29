// sandbox: `./gradlew` downloads the Gradle distribution from services.gradle.org,
// which a sandbox cannot reach. This -javaagent (JAVA_TOOL_OPTIONS of every card, written by the scheduler) does
// nothing unless the JVM's main is the Gradle wrapper; then, before the wrapper's main() runs, it hands the wrapper's
// properties file to prepare.py, which puts the same distribution from the dependency cache where the wrapper
// looks for it. The repository, gradlew and gradle-wrapper.properties stay as they are.
// Compiled for Java 8 (agent-env JDK 8/17/21 all load it). Never throws: any problem leaves the wrapper as it was.
package sandbox.hook;

import java.io.File;
import java.lang.instrument.Instrumentation;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.TimeUnit;

public final class GradleWrapperHook {
    private GradleWrapperHook() {}

    public static void premain(String agentArgs, Instrumentation inst) {
        try {
            run(agentArgs);
        } catch (Throwable t) {
            System.err.println("[sandbox] Gradle wrapper hook: " + t);
        }
    }

    /** The wrapper jar this JVM starts, or null when it is not the Gradle wrapper. */
    static File wrapperJar(String command, String classPath) {
        if (command == null) {
            return null;
        }
        String first = command.trim().split(" ", 2)[0];
        if (first.endsWith("gradle-wrapper.jar")) {          // gradlew: java ... -jar gradle/wrapper/gradle-wrapper.jar
            return new File(first);
        }
        if (first.equals("org.gradle.wrapper.GradleWrapperMain") && classPath != null) {  // older gradlew: -classpath
            for (String p : classPath.split(File.pathSeparator)) {
                if (p.endsWith("gradle-wrapper.jar")) {
                    return new File(p);
                }
            }
        }
        return null;
    }

    static void run(String agentArgs) throws Exception {
        String command = System.getProperty("sun.java.command");
        File jar = wrapperJar(command, System.getProperty("java.class.path"));
        if (jar == null) {
            return;
        }
        jar = jar.getAbsoluteFile();
        File props = new File(jar.getParentFile(), jar.getName().replaceFirst("\\.jar$", ".properties"));
        File root = jar.getParentFile().getParentFile().getParentFile();
        String script = agentArgs != null && !agentArgs.isEmpty() ? agentArgs
                : new File(new File(GradleWrapperHook.class.getProtectionDomain().getCodeSource().getLocation().toURI())
                        .getParentFile(), "prepare.py").getPath();
        if (!props.isFile() || !new File(script).isFile()) {
            return;
        }
        List<String> cmd = new ArrayList<String>();
        cmd.add(new File("/usr/bin/python3").canExecute() ? "/usr/bin/python3" : "python3");
        cmd.add(script);
        cmd.add(props.getPath());
        cmd.add(root.getPath());
        String[] parts = command.trim().split(" ");
        for (int i = 1; i < parts.length; i++) {
            if (!parts[i].isEmpty()) {
                cmd.add(parts[i]);
            }
        }
        ProcessBuilder pb = new ProcessBuilder(cmd);
        String guh = System.getProperty("gradle.user.home");
        if (guh != null) {
            pb.environment().put("SANDBOX_GRADLE_HOOK_GUH", guh);
        }
        pb.environment().remove("JAVA_TOOL_OPTIONS");
        pb.redirectInput(ProcessBuilder.Redirect.INHERIT);
        pb.redirectOutput(ProcessBuilder.Redirect.INHERIT);
        pb.redirectError(ProcessBuilder.Redirect.INHERIT);
        Process p = pb.start();
        if (!p.waitFor(30, TimeUnit.MINUTES)) {
            p.destroy();
        }
    }
}
