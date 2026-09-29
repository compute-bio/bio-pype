
<h1><img src="./docs/_static/bio_pype_logo.svg" width="50"> BIO pype </h1>


## About

Bio_pype is a robust pipeline management system designed specifically for bioinformatics workflows. It enhances scalability and reproducibility while simplifying daily bioinformatics analyses through a modular and flexible architecture.

The framework consists of three core components that work together to create efficient and maintainable analysis pipelines:

### Snippets

Snippets are the fundamental building blocks of bio_pype pipelines. They act as intelligent wrappers around bioinformatics tools by:

- Managing command-line arguments and validation
- Handling input/output preprocessing
- Providing consistent interfaces for tool execution
- Enabling seamless integration into larger workflows

### Pipelines

Pipelines orchestrate multi-step analyses by combining snippets in a defined order. They are:

- Defined using clear and maintainable YAML configurations
- Capable of handling complex dependency chains
- Easy to modify and extend
- Version controlled for reproducibility

### Profiles

Profiles manage execution environments and dependencies, allowing you to:

- Switch between different tool versions
- Configure reference data locations
- Manage system-specific settings
- Maintain consistent environments across executions

The profile system ensures that pipelines remain portable while accessing the correct versions of tools and data.

For detailed documentation, visit our [Read the Docs](http://bio-pype.readthedocs.io) site.


## Community and Discussions

![Matrix](https://img.shields.io/matrix/bio-pype%3Amatrix.org?logo=matrix&label=Bio-Pype%20matrix%20room&link=https%3A%2F%2Fmatrix.to%2F%23%2F%2523bio-pype%3Amatrix.org)

or

[![](https://dcbadge.limes.pink/api/server/dakaAyQhVP)](https://discord.gg/dakaAyQhVP)

