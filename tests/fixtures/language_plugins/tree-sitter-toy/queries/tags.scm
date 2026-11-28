; tags query for the toy test grammar (graphify language-plugin conventions)

(class_definition name: (identifier) @name) @definition.class

(class_definition
  name: (identifier)
  base: (identifier) @name) @reference.inherits

(class_definition
  (function_definition name: (identifier) @name) @definition.method)

(source_file
  (function_definition name: (identifier) @name) @definition.function)

(call receiver: (identifier) @receiver function: (identifier) @name) @reference.call
(call !receiver function: (identifier) @name) @reference.call

(import_statement path: (string) @name) @reference.import
