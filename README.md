# BIO pype

[![Codacy Badge](https://app.codacy.com/project/badge/Grade/512653995b054d759860a4fadbb4f4a0)](https://www.codacy.com/bb/ffavero/bio_pype/dashboard?utm_source=ffavero@bitbucket.org&utm_medium=referral&utm_content=ffavero/bio_pype&utm_campaign=Badge_Grade)
[![Codacy Badge](https://app.codacy.com/project/badge/Coverage/512653995b054d759860a4fadbb4f4a0)](https://www.codacy.com/bb/ffavero/bio_pype/dashboard?utm_source=ffavero@bitbucket.org&utm_medium=referral&utm_content=ffavero/bio_pype&utm_campaign=Badge_Coverage)

[![DeepSource](https://deepsource.io/bb/ffavero/bio_pype.svg/?label=active+issues&show_trend=true)](https://deepsource.io/bb/ffavero/bio_pype/?ref=repository-badge)
[![DeepSource](https://deepsource.io/bb/ffavero/bio_pype.svg/?label=resolved+issues&show_trend=true)](https://deepsource.io/bb/ffavero/bio_pype/?ref=repository-badge)

## About

Much like other pipeline/workflow managers, `bio_pype` offers improvements in
scalability, reproducibility while also simplifying the daily use of
bioinformatic analyses.

`Bio_pype` provides a modular framework for building analysis pipelines.
Three major components define the behavior of the system: Snippets, Pipelines
and Profiles.

### Snippets

Snippets represent the basic unit of the pipeline. Snippets essentially
act as wrappers that are responsible for packaging command-line arguments,
performing any required preprocessing, and executing the target tool.
Most importantly, they provide a uniform interface that is used by `bio_pype`
to concatenate analysis steps into a pipeline.

### Pipelines

A pipeline is a sequential series of steps required to execute a multi-stage
analysis. In bio_pype, a pipeline is defined using a YAML file that outlines
the order and combination of snippets required.

### Profiles

Profiles provide a list of dependencies available to the snippets and
pipelines. Information such as the location of genomes, annotation databases,
and applications are contained within the profile file. Profiles provide a
mechanism for switching between versions of a pipeline that utilise different
dependencies while still maintaining the structure of the pipeline.

More details at [read the docs][1]

[1]: http://bio-pype.readthedocs.io
