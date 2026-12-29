import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Base64;
import java.util.Properties;

// Use the same Properties parser and relative-path base as Android Gradle.
class SigningInputs {
    public static void main(String[] args) throws Exception {
        Path root = Path.of(args[0]).toAbsolutePath().normalize();
        Path android = root.resolve("android");
        Path settings = root.resolve("private/secrets/android/signing.properties");
        Properties properties = new Properties();
        try (var input = Files.newInputStream(settings)) {
            properties.load(input);
        }
        for (String name : new String[]{"storeFile", "storePassword", "keyAlias", "keyPassword"}) {
            if (properties.getProperty(name, "").isBlank()) {
                throw new IllegalArgumentException("private/secrets/android/signing.properties must define " + name);
            }
        }
        Path key = android.resolve(properties.getProperty("storeFile")).normalize();
        if (!Files.isRegularFile(key)) {
            throw new IllegalArgumentException("The configured signing key does not exist");
        }
        for (Path path : new Path[]{settings, key}) {
            System.out.println(Base64.getEncoder().encodeToString(path.toString().getBytes(StandardCharsets.UTF_8)));
        }
    }
}
